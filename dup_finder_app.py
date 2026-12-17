# -*- coding: utf-8 -*-
"""중복 파일 찾기 - tkinter GUI.

핵심 로직은 dup_core.py 에 있고, 이 파일은 화면/스레드/큐만 담당한다.

구조
----
* 작업 1개 = (워커 함수, 전용 queue.Queue, CancelToken) 한 세트.
  이전 버전처럼 큐 하나를 폴러 여러 개가 나눠 쓰지 않는다.
* 워커는 무슨 일이 있어도 마지막에 ("__finish__",) 를 큐에 넣는다.
  그래서 예외가 나도 UI가 '실행 중' 상태로 잠기지 않는다.
* 진행 메시지는 dup_core 쪽에서 0.25초 간격으로 스로틀링되어 온다.
* 트리 표시는 제한 개수만큼만, 그것도 300행씩 나눠서 넣는다.
"""

from __future__ import annotations

import dataclasses
import os
import queue
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, ttk

import dup_core as core
import monitoring
import review_tools
import next_features as features
import scan_state as state

TREE_DISPLAY_LIMIT = 3000          # 화면에 표시할 최대 파일 행 수
TREE_INSERT_CHUNK = 300            # 한 번에 트리에 넣을 행 수
POLL_INTERVAL_MS = 60              # 큐 폴링 주기
MAX_LOG_LINES = 2000               # 로그 위젯 최대 줄 수
FAILURE_LOG_PREVIEW = 20           # 실패 항목을 로그에 몇 개까지 보여줄지
EMPTY_DIR_LOG_PREVIEW = 50
APP_VERSION = "2.3.0"

# --- 디자인 토큰 ------------------------------------------------------
# UI는 Pretendard 4가지 굵기(Regular/Medium/SemiBold/Bold)로 구성하고,
# 토스플레이스 앱 화면을 참고한 라이트 카드 + 파란 강조색 톤을 쓴다.
FONT = "Pretendard"              # Regular/Bold 패밀리
FONT_PATH = "Pretendard"         # 경로 표시 패밀리
FONT_MD = "Pretendard Medium"    # 본문/라벨용 중간 굵기 (폴백 = FONT)
FONT_SB = "Pretendard SemiBold"  # 강조/버튼용 세미볼드 (폴백 = FONT)
# 작은 글씨(9~11pt)용. Pretendard는 OTF(CFF) 글꼴이라 Windows가 ClearType 없이
# 흐릿하게 그린다. 큰 제목은 괜찮지만 본문·설명·표처럼 작은 글씨는 흐려
# 보이므로, Windows에 맞춰 다듬어진 맑은 고딕(TrueType)을 쓴다.
TEXT_MD = "Malgun Gothic"
TEXT_SB = "Malgun Gothic"        # 굵게는 (TEXT_SB, 크기, "bold")로 쓴다
COLOR_BG = "#F2F4F8"
COLOR_CARD = "#FFFFFF"
COLOR_BORDER = "#E4E9F1"
COLOR_TEXT = "#191F28"
# 글자색은 흰 배경 대비 4.5:1 이상(WCAG AA)을 지킨다. Pretendard OTF는
# Windows GDI에서 획이 얇게 그려져, 옅은 회색이면 흐려 보이기 때문이다.
COLOR_BODY = "#333D4B"      # 대비 11:1
COLOR_MUTED = "#4E5968"     # 대비 7.3:1 (라벨, 표 머리글)
COLOR_SUBTLE = "#6B7684"    # 대비 4.6:1 (힌트, 보조 설명)
COLOR_DISABLED = "#B0B8C1"  # 비활성 글자와 대기 상태 점 (읽을 필요 없음)
COLOR_PRIMARY = "#3182F6"
COLOR_PRIMARY_DARK = "#2160D4"
COLOR_PRIMARY_SOFT = "#EAF2FF"
COLOR_TEAL = "#0F766E"
COLOR_TEAL_SOFT = "#ECFDF5"
COLOR_GREEN = "#0E7A4B"
COLOR_GREEN_SOFT = "#EDFDF3"
COLOR_AMBER = "#B45309"
COLOR_AMBER_SOFT = "#FFF7ED"
COLOR_RED = "#D92D20"
COLOR_RED_SOFT = "#FFF1F2"
COLOR_GROUP_BG = "#F7F9FC"

CARD_RADIUS = 16
CARD_INSET = 6

KEEP_RULE_NEWEST = "최신 수정 파일 유지"
KEEP_RULE_OLDEST = "오래된 수정 파일 유지"
KEEP_RULE_SHORTEST = "경로가 짧은 파일 유지"
KEEP_RULE_MANUAL = "직접 선택"
KEEP_RULE_CSV = "CSV 계획 사용"
KEEP_RULE_BASE = (KEEP_RULE_NEWEST, KEEP_RULE_OLDEST, KEEP_RULE_SHORTEST,
                  KEEP_RULE_MANUAL)
# 두 폴더 비교 모드에서만 목록에 추가되는 기준
KEEP_RULE_FIRST = "순위 높은 폴더 파일 유지"
KEEP_RULE_SECOND = "순위 낮은 폴더 파일 유지"
KEEP_RULE_COMPARE = (KEEP_RULE_FIRST, KEEP_RULE_SECOND) + KEEP_RULE_BASE

KIND_LABELS = {
    "image": "이미지",
    "video": "동영상",
    "doc": "문서",
    "other": "기타",
}


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, "기타")


def _fmt_seconds(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.1f}초"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}분 {sec}초"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간 {minutes}분"


def _rounded_points(x1: float, y1: float, x2: float, y2: float,
                    radius: float) -> list[float]:
    """Canvas smooth polygon으로 둥근 사각형을 그리기 위한 점 목록."""
    radius = max(0.0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + radius, y1, x2 - radius, y1, x2, y1,
        x2, y1 + radius, x2, y2 - radius, x2, y2,
        x2 - radius, y2, x1 + radius, y2, x1, y2,
        x1, y2 - radius, x1, y1 + radius, x1, y1,
    ]


class RoundedCard(tk.Frame):
    """연한 배경 위에 놓이는 흰색 둥근 카드.

    바깥 Frame은 grid/pack에 그대로 쓰고, 실제 내용은 ``.body``에 넣는다.
    모서리는 뒤쪽 Canvas에 그리므로 자식 위젯이 사각형이어도 카드 외곽은
    둥글게 보인다. 테두리와 그림자는 넣지 않는다.
    """

    def __init__(self, parent: tk.Misc, *, fill: str = COLOR_CARD,
                 bg: str = COLOR_BG, radius: int = CARD_RADIUS,
                 inset: int = CARD_INSET, outline: str = "",
                 **kwargs) -> None:
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0, **kwargs)
        self._fill = fill
        self._bg = bg
        self._radius = radius
        self._inset = inset
        self._outline = outline
        self._canvas = tk.Canvas(self, bg=bg, bd=0, highlightthickness=0)
        self._canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self.body = tk.Frame(self, bg=fill, bd=0, highlightthickness=0)
        self.body.pack(fill="both", expand=True,
                       padx=inset, pady=inset)
        self._canvas.bind("<Configure>", self._redraw)
        self._canvas.bind("<Map>", self._redraw)

    def _redraw(self, _event=None) -> None:
        try:
            width = self._canvas.winfo_width()
            height = self._canvas.winfo_height()
        except tk.TclError:
            return
        if width < 4 or height < 4:
            return
        self._canvas.delete("card-bg")
        radius = min(self._radius, width // 2, height // 2)
        self._canvas.create_polygon(
            _rounded_points(1, 1, width - 1, height - 1, radius),
            smooth=True, splinesteps=28, fill=self._fill,
            outline=self._outline, width=1 if self._outline else 0,
            tags="card-bg")
        self._canvas.tag_lower("card-bg")

    def columnconfigure(self, index, cnf=None, **kw):
        return self.body.columnconfigure(index, cnf, **kw)

    def rowconfigure(self, index, cnf=None, **kw):
        return self.body.rowconfigure(index, cnf, **kw)


class ToggleCheck(tk.Frame):
    """테마에 기대지 않는 둥근 사각 체크 토글.

    ttk.Checkbutton의 지시자 색은 Windows 테마에서 제어할 수 없으므로
    Canvas로 직접 그려 파란 강조색과 일관된 모양을 유지한다.
    """

    def __init__(self, parent: tk.Misc, *, text: str,
                 variable: tk.BooleanVar, command=None,
                 bg: str = COLOR_CARD, fg: str = COLOR_BODY,
                 font=None, **kwargs) -> None:
        super().__init__(parent, bg=bg, cursor="hand2", **kwargs)
        self.variable = variable
        self._command = command
        self._bg = bg
        self._fg = fg
        self._enabled = True
        if font is None:
            font = (TEXT_MD, 10)
        self._box = tk.Canvas(self, width=20, height=20, bg=bg,
                              highlightthickness=0, bd=0, cursor="hand2")
        self._box.pack(side="left")
        self._label = tk.Label(self, text=text, bg=bg, fg=fg,
                               font=font, cursor="hand2")
        self._label.pack(side="left", padx=(8, 0))
        for widget in (self, self._box, self._label):
            widget.bind("<Button-1>", self._on_click)
        self._trace = self.variable.trace_add("write",
                                              lambda *_: self._sync())
        self._sync()

    def _sync(self) -> None:
        try:
            checked = bool(self.variable.get())
        except tk.TclError:
            return
        self._box.delete("all")
        outline = COLOR_PRIMARY if checked else "#D6DDE8"
        fill = COLOR_PRIMARY if checked else COLOR_CARD
        if not self._enabled:
            outline = "#E3E8EF"
            fill = "#F2F4F8" if not checked else "#C3DAF9"
        self._box.create_polygon(_rounded_points(1, 1, 19, 19, 6),
                                 smooth=True, splinesteps=20,
                                 fill=fill, outline=outline, width=1)
        if checked:
            self._box.create_line(6, 10, 9, 13, 15, 7, fill="#FFFFFF",
                                  width=2, capstyle="round",
                                  joinstyle="round")

    def _on_click(self, _event=None):
        if not self._enabled:
            return "break"
        try:
            self.variable.set(not bool(self.variable.get()))
        except tk.TclError:
            return "break"
        if self._command is not None:
            self._command()
        return "break"

    def configure(self, cnf=None, **kw):
        """작업 중 버튼 일괄 잠금(configure(state=...))도 받는다."""
        state = kw.pop("state", None)
        if state is not None:
            self.set_enabled(state != "disabled")
        if cnf or kw:
            return super().configure(cnf, **kw)
        return None

    config = configure

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        fg = self._fg if enabled else COLOR_DISABLED
        cursor = "hand2" if enabled else "arrow"
        self.configure(cursor=cursor)
        self._box.configure(cursor=cursor)
        self._label.configure(fg=fg, cursor=cursor)
        self._sync()

    def destroy(self) -> None:
        try:
            self.variable.trace_remove("write", self._trace)
        except (tk.TclError, AttributeError):
            pass
        super().destroy()


def _register_bundled_fonts() -> None:
    """fonts/에 포함한 Pretendard 굵기 파일을 현재 프로세스에만 등록한다.

    시스템에 폰트를 설치하지 않으므로 관리자 권한이 필요 없고,
    앱을 지우면 폰트도 함께 사라진다. 정적 OTF는 굵기마다 별도
    family(예: Pretendard SemiBold)로 열거된다. 등록에 실패해도 UI는
    설치된 Pretendard 또는 Malgun Gothic으로 폴백한다.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
        if not os.path.isdir(base):
            return
        for filename in sorted(os.listdir(base)):
            if not filename.lower().endswith((".otf", ".ttf")):
                continue
            path = os.path.join(base, filename)
            if os.path.isfile(path):
                # FR_PRIVATE: 이 프로세스에서만 보이는 폰트로 등록
                ctypes.windll.gdi32.AddFontResourceExW(path, 0x10, 0)
    except Exception:
        pass


def _resolve_fonts(root: tk.Tk) -> tuple[str, str]:
    """본문/경로/강조 폰트를 고른다.

    Pretendard는 역슬래시(U+005C)를 정상적으로 그리므로 경로에도
    그대로 쓸 수 있다. 번들 등록이 안 된 환경에서는 설치된 Pretendard,
    Pretendard JP 순으로 찾고, 마지막에는 Malgun Gothic으로 폴백한다.
    Malgun Gothic은 경로의 역슬래시가 원화 기호처럼 보이므로 경로
    텍스트만 Segoe UI로 분리한다.

    굵기별 폰트: 정적 OTF는 GDI가 굵기마다 별도 family로 열거하므로
    Medium/SemiBold 패밀리가 있으면 그 이름을 쓰고, 없을 때는 기본
    패밀리로 돌아간다. 강조 자리는 (FONT_SB, 크기, "bold") 형태로 쓰기
    때문에 폴백 환경에서도 Bold로 보인다.
    Tk 내장 폰트(메뉴·사본 등)도 Pretendard로 맞춘다.
    """
    global FONT_MD, FONT_SB, TEXT_MD, TEXT_SB
    try:
        families = set(tkfont.families(root))
    except tk.TclError:
        families = set()
    if "Pretendard" in families:
        font = path = "Pretendard"
    elif "Pretendard JP" in families:
        font = path = "Pretendard JP"
    else:
        font, path = "Malgun Gothic", "Segoe UI"

    medium = f"{font} Medium"
    semibold = f"{font} SemiBold"
    FONT_MD = medium if medium in families else font
    FONT_SB = semibold if semibold in families else font
    # 경로 글자도 Regular는 GDI에서 너무 가늘어 Medium을 쓴다.
    if path == font:
        path = FONT_MD

    # 작은 글씨는 선명하게 그려지는 맑은 고딕. 맑은 고딕은 역슬래시를
    # 원화 기호(₩)로 그리므로 경로만 Segoe UI로 쓴다(한글은 자동 대체).
    # 한국어 Windows는 글꼴 목록에 영어 이름 대신 "맑은 고딕"으로 보여 준다.
    malgun = next((name for name in ("Malgun Gothic", "맑은 고딕")
                   if name in families), "")
    if malgun:
        TEXT_MD = TEXT_SB = malgun
        if "Segoe UI" in families:
            path = "Segoe UI"
    else:
        TEXT_MD, TEXT_SB = FONT_MD, FONT_SB

    for key in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkCaptionFont",
                "TkIconFont", "TkTooltipFont", "TkSmallCaptionFont"):
        try:
            tkfont.nametofont(key).configure(family=TEXT_MD, size=10)
        except (tk.TclError, KeyError):
            pass
    return font, path


_register_bundled_fonts()


class DupFinderApp:
    # ------------------------------------------------------------------
    # 생성 / UI
    # ------------------------------------------------------------------
    def __init__(self, root: tk.Tk) -> None:
        global FONT, FONT_PATH
        self.root = root
        FONT, FONT_PATH = _resolve_fonts(root)
        self._configure_window()

        # 상태
        self._protect = tk.BooleanVar(value=False)
        self._guard = None
        self._locked = set()
        self._page = 0
        self._page_text = tk.StringVar()
        self._picked = set()
        self._matching = set()
        self._scope = tk.StringVar(value="전체 유형")
        self._query = tk.StringVar()
        self._sort = tk.BooleanVar()
        self._minimum = tk.StringVar(value="0")
        self._selection = tk.StringVar()
        self.selected_dir = tk.StringVar(value="")
        # 비교할 폴더(2순위부터 순서대로). 비어 있으면 단일 폴더 검사
        self.compare_dirs: list[str] = []
        self._compare_roots: tuple[str, ...] = ()   # 현재 결과가 두 폴더 비교면 채움
        self._plan_from_csv = False                 # 현재 계획을 CSV에서 불러왔는지
        self.excluded_exts_var = tk.StringVar(value="")
        self.use_trash_var = tk.BooleanVar(value=True)     # 휴지통으로 보내기
        self._closing = False                              # 작업 정리 후 종료 대기
        self.precise = tk.BooleanVar(value=False)
        self.exclusions = []
        self._resume_id = None                             # 이어하기 중인 검사 ID
        self._resume_precise = None                        # 이어하는 검사에만 쓰는 정밀 검사 여부
        self._delete_action = "삭제"                       # 진행 표시에 쓰는 말(삭제/격리)
        self.status_var = tk.StringVar(value="대기 중")
        self.delete_only_var = tk.BooleanVar(value=False)

        self.plan: list[core.PlanItem] = []
        self._busy = False
        self._task_label = ""
        self._task_start = 0.0
        self._task_info = None          # (on_message, on_done)
        self._queue: queue.Queue | None = None
        self._cancel: core.CancelToken | None = None
        self._worker: threading.Thread | None = None
        self._had_error = False

        self._tree_gen = 0
        self._tree_ops: list = []
        self._tree_pos = 0
        self._tree_truncated = False
        self._tree_total_items = 0
        self._tree_inserted = 0
        self._tree_announce = False

        # 트리 행 <-> PlanItem 매핑 (수동 유지 선택용)
        self._row_items: dict[str, core.PlanItem] = {}
        self._item_rows: dict[str, str] = {}
        self._group_nodes: dict[int, str] = {}
        self._group_items: dict[int, list[core.PlanItem]] = {}
        self._last_toggle_iid = ""
        self._last_toggle_at = 0.0
        self._context_item: core.PlanItem | None = None

        # 검토 화면 상태
        self._keep_rule_base_values = KEEP_RULE_BASE
        self._keep_rule_var = tk.StringVar(value=KEEP_RULE_NEWEST)
        self._log_visible = False
        self._empty_action_command = None
        self._steps: list[dict] = []
        self._review_widgets: list = []
        self.metric_vars: dict[str, tk.StringVar] = {}

        self._configure_style()
        self._build_ui()
        features.restore(self)
        self._bind_shortcuts()
        self._show_start()
        self._refresh_action_buttons()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------
    # 창 / 테마
    # ------------------------------------------------------------------
    def _configure_window(self) -> None:
        self.root.title("중복 파일 정리 · 해시 기반")
        self.root.configure(bg=COLOR_BG)

        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = min(1220, max(1020, screen_w - 120))
        height = min(820, max(700, screen_h - 120))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - 18)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(1020, 700)
        self._set_app_icon()

    def _set_app_icon(self) -> None:
        """외부 아이콘 파일 없이 앱 아이콘을 픽셀 단위로 그린다."""
        try:
            icon = tk.PhotoImage(width=32, height=32)
            icon.put(COLOR_PRIMARY, to=(0, 0, 32, 32))
            icon.put("#D8E7FF", to=(7, 8, 22, 28))
            icon.put("#FFFFFF", to=(12, 5, 27, 26))
            icon.put("#9CC0F8", to=(15, 10, 24, 11))
            icon.put("#9CC0F8", to=(15, 14, 24, 15))
            icon.put("#9CC0F8", to=(15, 18, 21, 19))
            icon.put(COLOR_GREEN, to=(20, 20, 30, 30))
            icon.put("#FFFFFF", to=(22, 24, 24, 26))
            icon.put("#FFFFFF", to=(24, 26, 26, 28))
            icon.put("#FFFFFF", to=(26, 22, 29, 25))
            self.root.iconphoto(True, icon)
            self._app_icon = icon          # 참조 유지
        except tk.TclError:
            self._app_icon = None

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        # 콤보박스 드롭다운 목록은 Tk 옵션 데이터베이스로만 색을 바꿀 수 있다.
        self.root.option_add("*TCombobox*Listbox.background", COLOR_CARD)
        self.root.option_add("*TCombobox*Listbox.foreground", COLOR_TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", COLOR_PRIMARY)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.root.option_add("*TCombobox*Listbox.font", (TEXT_MD, 10))

        style.configure(".", font=(TEXT_MD, 10), background=COLOR_BG,
                        foreground=COLOR_TEXT)
        style.configure("TLabel", background=COLOR_BG,
                        foreground=COLOR_TEXT, font=(TEXT_MD, 10))
        style.configure("TFrame", background=COLOR_BG)
        style.configure("TButton", font=(TEXT_MD, 10), padding=(16, 9),
                        relief="flat", borderwidth=1)

        style.configure("Primary.TButton", background=COLOR_PRIMARY,
                        foreground="#FFFFFF", bordercolor=COLOR_PRIMARY,
                        lightcolor=COLOR_PRIMARY, darkcolor=COLOR_PRIMARY,
                        focuscolor=COLOR_PRIMARY, padding=(24, 12),
                        font=(TEXT_SB, 11, "bold"))
        style.map("Primary.TButton",
                  background=[("active", COLOR_PRIMARY_DARK),
                              ("disabled", "#BFD7FB")],
                  foreground=[("disabled", "#F2F7FF")],
                  bordercolor=[("active", COLOR_PRIMARY_DARK),
                               ("disabled", "#BFD7FB")])

        style.configure("Secondary.TButton", background=COLOR_CARD,
                        foreground=COLOR_BODY, bordercolor="#DCE2EC",
                        lightcolor=COLOR_CARD, darkcolor=COLOR_CARD,
                        focuscolor=COLOR_CARD, padding=(16, 10),
                        font=(TEXT_MD, 10))
        style.map("Secondary.TButton",
                  background=[("active", "#F5F7FA"),
                              ("disabled", "#F8FAFC")],
                  foreground=[("disabled", COLOR_DISABLED)],
                  bordercolor=[("active", "#C6CEDA")])

        style.configure("Danger.TButton", background=COLOR_RED,
                        foreground="#FFFFFF", bordercolor=COLOR_RED,
                        lightcolor=COLOR_RED, darkcolor=COLOR_RED,
                        focuscolor=COLOR_RED, padding=(22, 11),
                        font=(TEXT_SB, 10, "bold"))
        style.map("Danger.TButton",
                  background=[("active", "#B42318"),
                              ("disabled", "#F5C6C4")],
                  foreground=[("disabled", "#FFF7F7")],
                  bordercolor=[("active", "#B42318"),
                               ("disabled", "#F5C6C4")])

        style.configure("Ghost.TButton", background=COLOR_CARD,
                        foreground=COLOR_BODY, borderwidth=0,
                        padding=(10, 7), font=(TEXT_MD, 9))
        style.map("Ghost.TButton",
                  background=[("active", "#F2F4F8"),
                              ("disabled", COLOR_CARD)],
                  foreground=[("active", COLOR_TEXT),
                              ("disabled", COLOR_DISABLED)])

        style.configure("ToolGhost.TButton", background=COLOR_BG,
                        foreground=COLOR_BODY, borderwidth=0,
                        padding=(10, 7), font=(TEXT_MD, 9))
        style.map("ToolGhost.TButton",
                  background=[("active", "#E7ECF3"),
                              ("disabled", COLOR_BG)],
                  foreground=[("active", COLOR_TEXT),
                              ("disabled", COLOR_DISABLED)])

        style.configure("Stop.TButton", background=COLOR_RED_SOFT,
                        foreground=COLOR_RED, bordercolor="#FBD5D7",
                        lightcolor=COLOR_RED_SOFT,
                        darkcolor=COLOR_RED_SOFT, padding=(14, 6),
                        font=(TEXT_MD, 9))
        style.map("Stop.TButton",
                  background=[("active", "#FFE4E6"),
                              ("disabled", "#F8FAFC")],
                  foreground=[("disabled", "#CBD5E1")])

        style.configure("App.TEntry", fieldbackground=COLOR_CARD,
                        background=COLOR_CARD, foreground=COLOR_TEXT,
                        bordercolor="#DCE2EC", lightcolor="#DCE2EC",
                        darkcolor="#DCE2EC", insertcolor=COLOR_TEXT,
                        padding=(12, 9), font=(TEXT_MD, 10))
        style.map("App.TEntry",
                  bordercolor=[("focus", COLOR_PRIMARY)],
                  lightcolor=[("focus", COLOR_PRIMARY)],
                  darkcolor=[("focus", COLOR_PRIMARY)])

        style.configure("App.TCombobox", fieldbackground=COLOR_CARD,
                        background=COLOR_CARD, foreground=COLOR_TEXT,
                        bordercolor="#DCE2EC", lightcolor="#DCE2EC",
                        darkcolor="#DCE2EC", arrowcolor=COLOR_MUTED,
                        padding=(10, 8), font=(TEXT_MD, 10))
        style.map("App.TCombobox",
                  fieldbackground=[("readonly", COLOR_CARD)],
                  foreground=[("readonly", COLOR_TEXT)],
                  bordercolor=[("focus", COLOR_PRIMARY)],
                  lightcolor=[("focus", COLOR_PRIMARY)],
                  darkcolor=[("focus", COLOR_PRIMARY)])

        style.configure("Treeview", background=COLOR_CARD,
                        fieldbackground=COLOR_CARD, foreground=COLOR_TEXT,
                        rowheight=38, font=(FONT_PATH, 10), borderwidth=0,
                        relief="flat")
        style.configure("Treeview.Heading", background=COLOR_GROUP_BG,
                        foreground=COLOR_MUTED, font=(TEXT_SB, 9, "bold"),
                        padding=(12, 10), relief="flat", borderwidth=0)
        style.map("Treeview.Heading",
                  background=[("active", "#EFF3F8")])
        style.map("Treeview",
                  background=[("selected", COLOR_PRIMARY_SOFT)],
                  foreground=[("selected", COLOR_TEXT)])

        style.configure("App.Horizontal.TProgressbar",
                        troughcolor="#E7ECF3", background=COLOR_PRIMARY,
                        bordercolor="#E7ECF3", lightcolor=COLOR_PRIMARY,
                        darkcolor=COLOR_PRIMARY, thickness=8)
        style.configure("TScrollbar", background="#C9D2DE",
                        troughcolor=COLOR_BG, bordercolor=COLOR_BG,
                        arrowcolor=COLOR_MUTED, relief="flat")
        style.configure("TSeparator", background=COLOR_BORDER)

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)

        self._buttons: dict[str, object] = {}
        self._build_header()
        self._build_stepper()

        self.content = tk.Frame(self.root, bg=COLOR_BG)
        self.content.grid(row=2, column=0, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)

        self._build_start_page()
        self._build_results_page()
        self._build_status_bar()
        self._build_log_drawer()

    # ------------------------------------------------------------------
    # 공통 UI 조각
    # ------------------------------------------------------------------
    @staticmethod
    def _card(parent, **kwargs) -> RoundedCard:
        return RoundedCard(parent, **kwargs)

    def _bind_hover(self, widget, normal_bg: str, hover_bg: str,
                    normal_fg: str | None = None,
                    hover_fg: str | None = None) -> None:
        def on_enter(_event=None):
            widget.configure(bg=hover_bg)
            if hover_fg is not None:
                widget.configure(fg=hover_fg)

        def on_leave(_event=None):
            widget.configure(bg=normal_bg)
            if normal_fg is not None:
                widget.configure(fg=normal_fg)

        widget.bind("<Enter>", on_enter)
        widget.bind("<Leave>", on_leave)

    def _draw_logo(self, canvas: tk.Canvas) -> None:
        # 둥근 파란 타일 + 겹친 문서 + 초록 확인 배지
        canvas.create_polygon(
            _rounded_points(2, 2, 38, 38, 12), smooth=True,
            splinesteps=28, fill=COLOR_PRIMARY, outline="")
        canvas.create_rectangle(10, 12, 24, 31, fill="#D8E7FF",
                                outline="")
        canvas.create_rectangle(16, 8, 31, 29, fill="#FFFFFF",
                                outline="")
        canvas.create_line(19, 14, 28, 14, fill="#9CC0F8", width=2)
        canvas.create_line(19, 18, 28, 18, fill="#9CC0F8", width=2)
        canvas.create_line(19, 22, 25, 22, fill="#9CC0F8", width=2)
        canvas.create_oval(23, 22, 36, 35, fill=COLOR_GREEN,
                           outline="#FFFFFF", width=2)
        canvas.create_line(27, 29, 30, 32, 34, 26,
                           fill="#FFFFFF", width=2)

    def _draw_hero(self, canvas: tk.Canvas) -> None:
        # 파란 강조색과 민트를 섞어 주요 기능을 밝게 보여 준다.
        canvas.create_oval(14, 8, 132, 126, fill="#EAF2FF", outline="")
        canvas.create_oval(120, 54, 202, 136, fill="#ECFDF5", outline="")
        # 뒤쪽 파일
        canvas.create_rectangle(55, 36, 121, 112, fill="#FFFFFF",
                                outline="#A9C9F7", width=2)
        canvas.create_polygon(104, 36, 121, 36, 121, 53,
                              fill="#F2F7FE", outline="#A9C9F7")
        canvas.create_line(68, 58, 106, 58, fill="#A9C9F7", width=3)
        canvas.create_line(68, 69, 106, 69, fill="#A9C9F7", width=3)
        canvas.create_line(68, 80, 94, 80, fill="#A9C9F7", width=3)
        # 앞쪽 파일
        canvas.create_rectangle(94, 22, 166, 105, fill="#FFFFFF",
                                outline=COLOR_PRIMARY, width=2)
        canvas.create_polygon(147, 22, 166, 22, 166, 41,
                              fill="#EAF2FF", outline=COLOR_PRIMARY)
        canvas.create_line(108, 46, 150, 46, fill="#7FAEF0", width=3)
        canvas.create_line(108, 58, 150, 58, fill="#7FAEF0", width=3)
        canvas.create_line(108, 70, 132, 70, fill="#7FAEF0", width=3)
        # 확인 배지
        canvas.create_oval(146, 88, 192, 134, fill=COLOR_GREEN,
                           outline="#FFFFFF", width=3)
        canvas.create_line(158, 111, 166, 119, 181, 101,
                           fill="#FFFFFF", width=4)
        # 작은 장식
        canvas.create_oval(36, 86, 46, 96, fill="#BFD9FA", outline="")
        canvas.create_oval(184, 26, 194, 36, fill="#99F6E4", outline="")

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=COLOR_CARD)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)

        logo = tk.Canvas(header, width=42, height=42, bg=COLOR_CARD,
                         highlightthickness=0)
        logo.grid(row=0, column=0, rowspan=2, padx=(26, 14), pady=15)
        self._draw_logo(logo)

        text_box = tk.Frame(header, bg=COLOR_CARD)
        text_box.grid(row=0, column=1, rowspan=2, sticky="w", pady=14)
        tk.Label(text_box, text="중복 파일 정리", bg=COLOR_CARD,
                 fg=COLOR_TEXT, font=(FONT_SB, 19, "bold")).pack(anchor="w")
        tk.Label(text_box,
                 text="해시로 확인하는 안전한 중복 파일 관리",
                 bg=COLOR_CARD, fg=COLOR_MUTED,
                 font=(TEXT_MD, 10)).pack(anchor="w", pady=(2, 0))

        right = tk.Frame(header, bg=COLOR_CARD)
        right.grid(row=0, column=2, rowspan=2, sticky="e",
                   padx=(12, 26), pady=14)
        tk.Label(right, text="✓  SHA-256 검증", bg=COLOR_GREEN_SOFT,
                 fg=COLOR_GREEN, font=(TEXT_SB, 9, "bold"),
                 padx=12, pady=7).pack(side="left", padx=(0, 8))
        help_btn = tk.Button(
            right, text="?  사용 방법", command=self._show_help,
            bg=COLOR_CARD, fg=COLOR_MUTED, activebackground="#F5F7FA",
            activeforeground=COLOR_TEXT, relief="flat", bd=0,
            highlightthickness=0, font=(TEXT_MD, 10), cursor="hand2",
            padx=10, pady=7)
        help_btn.pack(side="left")
        self._bind_hover(help_btn, COLOR_CARD, "#F5F7FA",
                         COLOR_MUTED, COLOR_TEXT)

        tk.Frame(header, bg=COLOR_BORDER, height=1).grid(
            row=2, column=0, columnspan=3, sticky="ew")

    def _build_stepper(self) -> None:
        bar = tk.Frame(self.root, bg=COLOR_CARD)
        bar.grid(row=1, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)
        tk.Frame(bar, bg=COLOR_BORDER, height=1).grid(
            row=1, column=0, sticky="ew")

        inner = tk.Frame(bar, bg=COLOR_CARD)
        inner.grid(row=0, column=0, sticky="w", padx=26, pady=9)
        steps = (
            ("폴더 선택", "검사할 위치 지정"),
            ("중복 검사", "해시로 내용 비교"),
            ("검토 및 정리", "유지 파일 확인 후 삭제"),
        )
        self._steps = []
        for index, (title, desc) in enumerate(steps, start=1):
            item = tk.Frame(inner, bg=COLOR_CARD)
            item.pack(side="left")
            badge = tk.Canvas(item, width=28, height=28, bg=COLOR_CARD,
                              highlightthickness=0)
            badge.pack(side="left", padx=(0, 9))
            oval = badge.create_oval(2, 2, 26, 26, fill="#E9EEF5",
                                     outline="")
            num = badge.create_text(14, 14, text=str(index),
                                    fill=COLOR_MUTED,
                                    font=(TEXT_SB, 9, "bold"))
            labels = tk.Frame(item, bg=COLOR_CARD)
            labels.pack(side="left")
            title_lbl = tk.Label(labels, text=title, bg=COLOR_CARD,
                                 fg=COLOR_MUTED, font=(TEXT_SB, 10, "bold"),
                                 anchor="w")
            title_lbl.pack(anchor="w")
            desc_lbl = tk.Label(labels, text=desc, bg=COLOR_CARD,
                                fg=COLOR_SUBTLE, font=(TEXT_MD, 10),
                                anchor="w")
            desc_lbl.pack(anchor="w")
            self._steps.append({
                "canvas": badge, "oval": oval, "num": num,
                "title": title_lbl, "desc": desc_lbl,
            })
            if index < len(steps):
                sep = tk.Frame(inner, width=38, height=1, bg=COLOR_BORDER)
                sep.pack(side="left", padx=18, pady=(14, 0))

    def _set_step(self, active: int) -> None:
        for index, step in enumerate(self._steps, start=1):
            if index < active:
                fill, badge_fg, text = COLOR_GREEN, "#FFFFFF", "✓"
                title_fg = COLOR_GREEN
            elif index == active:
                fill, badge_fg, text = COLOR_PRIMARY, "#FFFFFF", str(index)
                title_fg = COLOR_PRIMARY
            else:
                fill, badge_fg, text = "#E9EEF5", COLOR_MUTED, str(index)
                title_fg = COLOR_MUTED
            step["canvas"].itemconfigure(step["oval"], fill=fill)
            step["canvas"].itemconfigure(step["num"], text=text, fill=badge_fg)
            step["title"].configure(
                fg=title_fg,
                font=(TEXT_SB, 10, "bold" if index <= active else "normal"))
            step["desc"].configure(
                fg=COLOR_BODY if index == active else COLOR_SUBTLE)

    # ------------------------------------------------------------------
    # 시작 화면
    # ------------------------------------------------------------------
    def _build_start_page(self) -> None:
        self.start_page = tk.Frame(self.content, bg=COLOR_BG)
        self.start_page.grid(row=0, column=0, sticky="nsew")
        self.start_page.columnconfigure(0, weight=1)
        self.start_page.rowconfigure(0, weight=1)

        self.start_canvas = tk.Canvas(
            self.start_page, bg=COLOR_BG, highlightthickness=0, bd=0)
        self.start_canvas.grid(row=0, column=0, sticky="nsew")
        self._start_vbar = ttk.Scrollbar(
            self.start_page, orient="vertical",
            command=self.start_canvas.yview)
        self._start_vbar.grid(row=0, column=1, sticky="ns")
        self.start_canvas.configure(yscrollcommand=self._on_start_yscroll)

        self.start_inner = tk.Frame(self.start_canvas, bg=COLOR_BG)
        self.start_inner.columnconfigure(0, weight=1)
        self.start_inner.rowconfigure(3, weight=1)
        self._start_window = self.start_canvas.create_window(
            (0, 0), window=self.start_inner, anchor="nw")
        self.start_inner.bind("<Configure>", self._on_start_inner_configure)
        self.start_canvas.bind("<Configure>",
                               self._on_start_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_start_mousewheel,
                           add="+")

        self._build_hero_card()
        self._build_folder_card()
        self._build_options_card()
        tk.Label(
            self.start_inner,
            text=("팁  ·  결과 화면에서 '계획' 열을 클릭하거나 행을 "
                  "더블클릭하면 유지할 파일을 직접 바꿀 수 있습니다."),
            bg=COLOR_BG, fg=COLOR_SUBTLE, font=(TEXT_MD, 10),
            anchor="w").grid(row=3, column=0, sticky="sw",
                             padx=26, pady=(0, 4))

        self.start_footer = tk.Frame(self.start_page, bg=COLOR_BG)
        self.start_footer.grid(row=1, column=0, columnspan=2, sticky="ew")
        tk.Frame(self.start_footer, bg=COLOR_BORDER, height=1).pack(fill="x")
        self._build_start_actions(self.start_footer)

    def _on_start_yscroll(self, first: str, last: str) -> None:
        """시작 화면의 세로 스크롤이 필요할 때만 막대를 보여 준다."""
        try:
            self._start_vbar.set(first, last)
            overflow = float(first) > 0.001 or float(last) < 0.999
            if overflow:
                if not self._start_vbar.grid_info():
                    self._start_vbar.grid()
            elif self._start_vbar.grid_info():
                self._start_vbar.grid_remove()
        except (tk.TclError, TypeError, ValueError):
            pass

    def _on_start_inner_configure(self, _event=None) -> None:
        try:
            req_h = self.start_inner.winfo_reqheight()
            view_h = self.start_canvas.winfo_height()
            target = max(req_h, view_h)
            current = int(float(self.start_canvas.itemcget(
                self._start_window, "height") or 0))
            if current != target:
                self.start_canvas.itemconfigure(self._start_window,
                                                height=target)
            self.start_canvas.configure(
                scrollregion=self.start_canvas.bbox("all"))
        except (tk.TclError, ValueError):
            pass

    def _on_start_canvas_configure(self, event) -> None:
        try:
            self.start_canvas.itemconfigure(self._start_window,
                                            width=event.width)
        except tk.TclError:
            return
        self._on_start_inner_configure()

    def _on_start_mousewheel(self, event):
        if not self.start_page.winfo_ismapped():
            return None
        widget = event.widget
        while widget is not None and widget is not self.start_page:
            widget = getattr(widget, "master", None)
        if widget is None:
            return None
        try:
            first, last = self.start_canvas.yview()
        except tk.TclError:
            return None
        if first <= 0.0 and last >= 1.0:
            return None
        delta = int(-event.delta / 120) if event.delta else 0
        if delta == 0:
            delta = -1 if event.delta > 0 else 1
        self.start_canvas.yview_scroll(delta, "units")
        return "break"

    def _build_hero_card(self) -> None:
        card = self._card(self.start_inner)
        card.grid(row=0, column=0, sticky="ew", padx=24, pady=(12, 0))
        card.columnconfigure(0, weight=1)

        left = tk.Frame(card.body, bg=COLOR_CARD)
        left.grid(row=0, column=0, sticky="nsew", padx=(24, 8), pady=16)

        tk.Label(left, text="중복 파일, 안전하게 정리하세요",
                 bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 21, "bold"), anchor="w").pack(anchor="w")
        tk.Label(left,
                 text="해시로 내용을 확인하고, 그룹마다 꼭 한 개만 남깁니다.",
                 bg=COLOR_CARD, fg=COLOR_MUTED,
                 font=(TEXT_MD, 11), anchor="w").pack(anchor="w", pady=(4, 0))

        chips = tk.Frame(left, bg=COLOR_CARD)
        chips.pack(anchor="w", pady=(14, 0))
        for text, bg, fg in (
                ("✓  SHA-256 전체 검증", COLOR_GREEN_SOFT, COLOR_GREEN),
                ("✓  유지 파일 자동 보호", COLOR_PRIMARY_SOFT, COLOR_PRIMARY),
                ("✓  하드링크 제외", COLOR_TEAL_SOFT, COLOR_TEAL)):
            tk.Label(chips, text=text, bg=bg, fg=fg,
                     font=(TEXT_SB, 9, "bold"), padx=10, pady=5).pack(
                side="left", padx=(0, 6))

        art = tk.Canvas(card.body, width=214, height=134, bg=COLOR_CARD,
                        highlightthickness=0)
        art.grid(row=0, column=1, sticky="e", padx=(4, 18), pady=8)
        self._draw_hero(art)

    def _build_folder_card(self) -> None:
        card = self._card(self.start_inner)
        card.grid(row=1, column=0, sticky="ew", padx=24, pady=(10, 0))
        card.columnconfigure(0, weight=1)

        top = tk.Frame(card.body, bg=COLOR_CARD)
        top.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 0))
        tk.Label(top, text="검사할 폴더", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 13, "bold")).pack(side="left")
        # 여러 폴더 비교일 때만 보이는 순위 배지
        self._main_rank_badge = tk.Label(
            top, text="1순위 · 남길 쪽", bg=COLOR_PRIMARY_SOFT,
            fg=COLOR_PRIMARY, font=(TEXT_SB, 9, "bold"), padx=8, pady=2)
        self._main_hint = tk.Label(
            top, text="드라이브 전체 또는 특정 폴더를 선택하세요.",
            bg=COLOR_CARD, fg=COLOR_MUTED, font=(TEXT_MD, 10))
        self._main_hint.pack(side="left", padx=(10, 0), pady=(3, 0))

        path_field = RoundedCard(card.body, fill="#F5F7FA",
                                 bg=COLOR_CARD, radius=14, inset=4,
                                 outline="#E6EBF3")
        path_field.grid(row=1, column=0, sticky="ew", padx=18, pady=(10, 0))
        path_field.columnconfigure(1, weight=1)
        path_row = path_field.body

        icon = tk.Canvas(path_row, width=22, height=22, bg="#F5F7FA",
                         highlightthickness=0)
        icon.grid(row=0, column=0, padx=(10, 8), pady=6)
        icon.create_polygon(2, 7, 9, 7, 11, 5, 20, 5, 20, 18, 2, 18,
                            fill="#FFE18A", outline="")
        icon.create_rectangle(2, 8, 20, 18, fill="#FFC53D", outline="")

        self._path_label = tk.Label(
            path_row, text="아직 폴더를 선택하지 않았습니다",
            bg="#F5F7FA", fg=COLOR_SUBTLE, font=(FONT_PATH, 10),
            anchor="w", justify="left", wraplength=680)
        self._path_label.grid(row=0, column=1, sticky="ew", pady=6)

        self._buttons["dir"] = ttk.Button(
            path_row, text="폴더 선택", style="Secondary.TButton",
            command=self.on_select_dir)
        self._buttons["dir"].grid(row=0, column=2, padx=(8, 4), pady=4)

        quick = tk.Frame(card.body, bg=COLOR_CARD)
        quick.grid(row=2, column=0, sticky="ew", padx=18, pady=(10, 0))
        tk.Label(quick, text="빠른 선택", bg=COLOR_CARD, fg=COLOR_SUBTLE,
                 font=(TEXT_SB, 9, "bold")).pack(side="left", padx=(0, 8))
        # OneDrive 폴더 백업을 켜면 문서·사진·바탕 화면이 OneDrive 안으로
        # 옮겨지므로, 고정 경로 대신 Windows가 알려 주는 실제 위치를 쓴다.
        locations = (
            ("다운로드", core.known_folder("downloads")),
            ("사진", core.known_folder("pictures")),
            ("문서", core.known_folder("documents")),
            ("바탕 화면", core.known_folder("desktop")),
        )
        shown = 0
        for label, path in locations:
            if not os.path.isdir(path):
                continue
            btn = tk.Button(
                quick, text=label, command=lambda p=path: self._set_folder(p),
                bg=COLOR_CARD, fg=COLOR_PRIMARY, activebackground=COLOR_PRIMARY_SOFT,
                activeforeground=COLOR_PRIMARY_DARK, relief="flat", bd=0,
                highlightthickness=0, font=(TEXT_MD, 10), cursor="hand2",
                padx=10, pady=4)
            btn.pack(side="left", padx=(0, 2))
            self._bind_hover(btn, COLOR_CARD, COLOR_PRIMARY_SOFT,
                             COLOR_PRIMARY, COLOR_PRIMARY_DARK)
            self._buttons[f"quick_{shown}"] = btn
            shown += 1
        if not shown:
            tk.Label(quick, text="폴더 선택 버튼으로 위치를 지정하세요.",
                     bg=COLOR_CARD, fg=COLOR_SUBTLE,
                     font=(TEXT_MD, 10)).pack(side="left")

        self._build_compare_row(card.body)

    def _build_compare_row(self, parent: tk.Misc) -> None:
        """비교할 폴더 목록(선택). 지정하면 여러 폴더에 걸친 중복만 찾는다.

        위 '검사할 폴더'가 1순위, 목록의 순서대로 2·3·4…순위다. 같은 파일이
        여러 폴더에 있으면 순위가 가장 높은 폴더의 파일을 남긴다.
        """
        top = tk.Frame(parent, bg=COLOR_CARD)
        top.grid(row=3, column=0, sticky="ew", padx=18, pady=(14, 0))
        tk.Frame(parent, bg=COLOR_BORDER, height=1).grid(
            row=3, column=0, sticky="ew", padx=18, pady=(16, 0))
        top.grid_configure(row=4, pady=(14, 0))
        tk.Label(top, text="비교할 폴더", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 13, "bold")).pack(side="left")
        tk.Label(top, text="선택 · 다른 드라이브/파티션의 폴더와 겹치는 파일을 찾습니다.",
                 bg=COLOR_CARD, fg=COLOR_MUTED, font=(TEXT_MD, 10)).pack(
            side="left", padx=(10, 0), pady=(3, 0))

        self._compare_list = tk.Frame(parent, bg=COLOR_CARD)
        self._compare_list.grid(row=5, column=0, sticky="ew", padx=18,
                                pady=(10, 0))
        self._compare_list.columnconfigure(0, weight=1)

        bottom = tk.Frame(parent, bg=COLOR_CARD)
        bottom.grid(row=6, column=0, sticky="ew", padx=18, pady=(10, 14))
        self._buttons["compare_add"] = ttk.Button(
            bottom, text="+  비교할 폴더 추가", style="Secondary.TButton",
            command=self.on_add_compare_dir)
        self._buttons["compare_add"].pack(side="left")
        self._combined = tk.BooleanVar(value=False)
        self._buttons["combined"] = ToggleCheck(
            bottom, text="병렬 통합 검사 (폴더 내부 포함)",
            variable=self._combined, command=self._sync_compare_mode,
            bg=COLOR_CARD)
        self._buttons["combined"].pack(side="left", padx=(12, 0))
        self._compare_hint = tk.Label(
            bottom, text="", bg=COLOR_CARD, fg=COLOR_SUBTLE,
            font=(TEXT_MD, 10), anchor="w", justify="left", wraplength=330)
        self._compare_hint.pack(side="left", padx=(12, 0))
        self._render_compare_list()

    def _render_compare_list(self) -> None:
        """비교 폴더 목록을 다시 그린다(행마다 순위·경로·위로·빼기)."""
        for key in [k for k in self._buttons if k.startswith("cmp_")]:
            del self._buttons[key]
        for child in self._compare_list.winfo_children():
            child.destroy()
        self._sync_compare_mode()

        if not self.compare_dirs:
            self._compare_list.grid_remove()
            return
        self._compare_list.grid()

        for index, path in enumerate(self.compare_dirs):
            field = RoundedCard(self._compare_list, fill="#F5F7FA",
                                bg=COLOR_CARD, radius=14, inset=4,
                                outline="#E6EBF3")
            field.grid(row=index, column=0, sticky="ew",
                       pady=(0 if index == 0 else 6, 0))
            field.columnconfigure(1, weight=1)
            row = field.body
            tk.Label(row, text=f"{index + 2}순위", bg="#F5F7FA",
                     fg=COLOR_PRIMARY, font=(TEXT_SB, 9, "bold"),
                     width=5).grid(row=0, column=0, padx=(10, 6), pady=6)
            tk.Label(row, text=path, bg="#F5F7FA", fg=COLOR_TEXT,
                     font=(FONT_PATH, 10), anchor="w", justify="left",
                     wraplength=560).grid(row=0, column=1, sticky="ew", pady=6)
            if index > 0:
                up = ttk.Button(row, text="↑ 위로", style="Secondary.TButton",
                                command=lambda i=index: self._move_compare_dir(i))
                up.grid(row=0, column=2, padx=(8, 0), pady=4)
                self._buttons[f"cmp_up_{index}"] = up
            rm = ttk.Button(row, text="빼기", style="Secondary.TButton",
                            command=lambda i=index: self._remove_compare_dir(i))
            rm.grid(row=0, column=3, padx=(6, 4), pady=4)
            self._buttons[f"cmp_rm_{index}"] = rm

    def _sync_compare_mode(self) -> None:
        """비교 폴더 유무에 맞춰 1순위 배지, 안내 문구, 실행 버튼 이름을 바꾼다."""
        count = len(self.compare_dirs)
        if count:
            if not self._main_rank_badge.winfo_manager():
                self._main_rank_badge.pack(side="left", padx=(10, 0),
                                           pady=(3, 0), before=self._main_hint)
            self._compare_hint.configure(
                text=("같은 파일이 여러 곳에 있으면 순위가 높은 폴더의 파일을 "
                      "남깁니다. '↑ 위로'로 순서를 바꿀 수 있습니다."))
            find_text = f"{count + 1}개 폴더 비교하기  →"
            if self._combined.get():
                self._compare_hint.configure(text="원본 보호를 끄면 1순위 내부 사본도 삭제 후보입니다.")
                find_text = f"{count + 1}개 폴더 통합 검사  →"
        else:
            self._main_rank_badge.pack_forget()
            self._compare_hint.configure(
                text="추가하지 않으면 위 폴더 하나만 검사합니다.")
            find_text = "중복 파일 찾기  →"
        if "find" in self._buttons:
            self._buttons["find"].configure(text=find_text)

    def on_add_compare_dir(self) -> None:
        d = filedialog.askdirectory(
            title="비교할 폴더 추가 (다른 드라이브/파티션 가능)",
            parent=self.root)
        if not d:
            return
        path = os.path.normpath(d)
        if not self._allowed_root(path):
            return
        main = self.selected_dir.get().strip()
        # 위 폴더를 아직 고르지 않았으면 비교 폴더끼리만 확인한다.
        candidates = ([main] if main else []) + self.compare_dirs + [path]
        try:
            if len(candidates) >= 2:
                core.validate_compare_roots(*candidates)
        except ValueError as exc:
            messagebox.showwarning(
                "추가할 수 없음", f"{path}\n\n{exc}", parent=self.root)
            return
        self.compare_dirs.append(path)
        self._render_compare_list()
        self._refresh_action_buttons()
        self.status_var.set(
            f"비교할 폴더 {len(self.compare_dirs)}개 · 병렬 통합 검사를 선택하면 내부 중복도 찾습니다")
        self._set_status_dot(COLOR_PRIMARY)

    def _move_compare_dir(self, index: int) -> None:
        if 0 < index < len(self.compare_dirs):
            dirs = self.compare_dirs
            dirs[index - 1], dirs[index] = dirs[index], dirs[index - 1]
            self._render_compare_list()

    def _remove_compare_dir(self, index: int) -> None:
        if 0 <= index < len(self.compare_dirs):
            del self.compare_dirs[index]
            self._render_compare_list()
            self._refresh_action_buttons()

    def _build_options_card(self) -> None:
        card = self._card(self.start_inner)
        card.grid(row=2, column=0, sticky="ew", padx=24, pady=(10, 0))
        card.columnconfigure(3, weight=1)

        tk.Label(card.body, text="검사 옵션", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 13, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w", padx=18, pady=(14, 0))

        tk.Label(card.body, text="제외할 확장자", bg=COLOR_CARD,
                 fg=COLOR_BODY, font=(TEXT_MD, 10)).grid(
            row=1, column=0, sticky="w", padx=(18, 8), pady=(12, 0))
        ttk.Entry(card.body, textvariable=self.excluded_exts_var, width=32,
                  style="App.TEntry").grid(row=1, column=1, sticky="w",
                                           pady=(12, 0))
        tk.Label(card.body, text="쉼표로 구분 · 예: .html, .htm",
                 bg=COLOR_CARD, fg=COLOR_SUBTLE,
                 font=(TEXT_MD, 10)).grid(
            row=1, column=2, sticky="w", padx=(10, 18), pady=(13, 0))

        self._buttons["protect"] = ToggleCheck(
            card.body,
            text="원본 보호 · 1순위 드라이브 전체 유지 (같은 드라이브의 다른 폴더 포함)",
            variable=self._protect, bg=COLOR_CARD)
        self._buttons["protect"].grid(row=2, column=0, columnspan=3,
                                      sticky="w", padx=18, pady=(10, 0))
        history = tk.Frame(card.body, bg=COLOR_CARD)
        history.grid(row=2, column=3, rowspan=2, sticky="e", padx=18)
        self._buttons["resume"] = ttk.Button(
            history, text="중단 검사 이어하기", style="Ghost.TButton",
            command=lambda: review_tools.history(self))
        self._buttons["resume"].pack(side="top", anchor="e")
        self._buttons["clear_history"] = ttk.Button(
            history, text="검사 기록 지우기", style="Ghost.TButton",
            command=self._clear_history)
        self._buttons["clear_history"].pack(side="top", anchor="e")
        self._buttons["exclude_dirs"] = ttk.Button(history,text="제외 폴더 (0)",
            style="Ghost.TButton",command=lambda: review_tools.exclusions(self))
        self._buttons["exclude_dirs"].pack(side="top",anchor="e")
        self._buttons["restore"] = ttk.Button(
            history, text="격리 파일 복원", style="Ghost.TButton",
            command=lambda: review_tools.quarantine_restore(self))
        self._buttons["restore"].pack(side="top", anchor="e")
        ToggleCheck(
            card.body, text="지운 파일을 휴지통으로 보내기 (권장)",
            variable=self.use_trash_var, command=self._sync_safety_note,
            bg=COLOR_CARD).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=18, pady=(8, 0))

        self._buttons["precise"] = ttk.Checkbutton(card.body, text="정밀 검사 · 캐시 무시",
                                                     variable=self.precise)
        self._buttons["precise"].grid(row=3,column=2,sticky="e",padx=8)
        safety = tk.Frame(card.body, bg=COLOR_AMBER_SOFT)
        safety.grid(row=4, column=0, columnspan=4, sticky="ew",
                    padx=18, pady=(10, 14))
        tk.Frame(safety, bg=COLOR_AMBER, width=3).pack(side="left", fill="y")
        self._safety_note = tk.Label(
            safety, text="",
            bg=COLOR_AMBER_SOFT, fg=COLOR_AMBER, font=(TEXT_MD, 10),
            anchor="w", justify="left", padx=10, pady=7,
            wraplength=940)
        self._safety_note.pack(side="left", fill="x", expand=True)
        self._sync_safety_note()

    def _sync_safety_note(self) -> None:
        if self.use_trash_var.get():
            text = ("지운 파일은 휴지통으로 갑니다. USB·네트워크 드라이브처럼 "
                    "휴지통이 없는 곳의 파일은 지우지 않고 건너뜁니다. "
                    "Windows·프로그램 폴더와 .git 같은 폴더는 검사하지 않습니다.")
        else:
            text = ("휴지통을 거치지 않는 완전 삭제입니다. 되돌릴 수 없으니 "
                    "확인 창에서 대상과 유지 파일을 다시 검토하세요.")
        self._safety_note.configure(text=text)

    def _build_start_actions(self, parent: tk.Misc) -> None:
        row = tk.Frame(parent, bg=COLOR_BG)
        row.pack(fill="x", padx=24, pady=(10, 10))

        self._buttons["find"] = ttk.Button(
            row, text="중복 파일 찾기  →", style="Primary.TButton",
            command=self.on_find)
        self._buttons["find"].pack(side="left")
        self._buttons["load"] = ttk.Button(
            row, text="CSV에서 불러오기", style="Secondary.TButton",
            command=self.on_load_csv)
        self._buttons["load"].pack(side="left", padx=(10, 0))
        self._buttons["empty"] = ttk.Button(
            row, text="빈 폴더 정리", style="Secondary.TButton",
            command=self.on_empty_dirs)
        self._buttons["empty"].pack(side="left", padx=(8, 0))
        self._find_hint = tk.Label(
            row, text="폴더를 선택하면 검사할 수 있습니다",
            bg=COLOR_BG, fg=COLOR_SUBTLE, font=(TEXT_MD, 10))
        self._find_hint.pack(side="left", padx=(12, 0))
        self._buttons["view_results"] = ttk.Button(
            row, text="이전 결과 보기", style="Secondary.TButton",
            command=self._show_results)

    # ------------------------------------------------------------------
    # 결과 화면
    # ------------------------------------------------------------------
    def _build_results_page(self) -> None:
        self.results_page = tk.Frame(self.content, bg=COLOR_BG)
        self.results_page.grid(row=0, column=0, sticky="nsew")
        self.results_page.columnconfigure(0, weight=1)
        self.results_page.rowconfigure(3, weight=1)

        self._build_results_header()
        self._build_metric_cards()
        self._build_results_toolbar()
        self._build_tree_card()
        self._build_results_action_bar()

    def _build_results_header(self) -> None:
        header = tk.Frame(self.results_page, bg=COLOR_BG)
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(16, 0))
        header.columnconfigure(0, weight=1)

        left = tk.Frame(header, bg=COLOR_BG)
        left.grid(row=0, column=0, sticky="w")
        self._results_title_var = tk.StringVar(value="검사 결과")
        self._results_subtitle_var = tk.StringVar(
            value="SHA-256이 일치하는 확정 중복만 표시합니다.")
        tk.Label(left, textvariable=self._results_title_var, bg=COLOR_BG,
                 fg=COLOR_TEXT, font=(FONT_SB, 19, "bold")).pack(anchor="w")
        tk.Label(left, textvariable=self._results_subtitle_var,
                 bg=COLOR_BG, fg=COLOR_MUTED, font=(TEXT_MD, 10)).pack(
            anchor="w", pady=(1, 0))
        self._results_folder_label = tk.Label(
            left, text="", bg=COLOR_BG, fg=COLOR_SUBTLE, font=(FONT_PATH, 10),
            anchor="w", justify="left", wraplength=700)
        self._results_folder_label.pack(anchor="w", pady=(3, 0))

        right = tk.Frame(header, bg=COLOR_BG)
        right.grid(row=0, column=1, sticky="e")
        self._buttons["new_search"] = ttk.Button(
            right, text="폴더 변경", style="ToolGhost.TButton",
            command=self._show_start)
        self._buttons["new_search"].pack(side="left", padx=(0, 6))
        self._buttons["rescan"] = ttk.Button(
            right, text="다시 검색", style="Secondary.TButton",
            command=self.on_find)
        self._buttons["rescan"].pack(side="left")
        self._buttons["dashboard"] = ttk.Button(right,text="디스크 통계",command=lambda: review_tools.dashboard(self))
        self._buttons["dashboard"].pack(side="left",padx=4)
        self._build_results_filter(header)

    def _build_results_filter(self, header: tk.Frame) -> None:
        """검색·유형·크기 필터와 페이지 이동을 한 줄에 둔다."""
        tools = tk.Frame(header, bg=COLOR_BG)
        tools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))

        def label(text: str) -> None:
            tk.Label(tools, text=text, bg=COLOR_BG, fg=COLOR_MUTED,
                     font=(TEXT_MD, 10)).pack(side="left", padx=(12, 6))

        self._scope_combo = ttk.Combobox(
            tools, textvariable=self._scope, state="readonly", width=10,
            style="App.TCombobox",
            values=("전체 유형", "내부만", "폴더 간만", "혼합", "보호 포함"))
        self._scope_combo.pack(side="left")
        self._scope_combo.bind("<<ComboboxSelected>>",
                               lambda _e: self._on_filter_change())
        label("이름·경로")
        field = ttk.Entry(tools, textvariable=self._query, width=20,
                          style="App.TEntry")
        field.pack(side="left")
        field.bind("<Return>", lambda _e: self._on_filter_change())
        label("최소 MiB")
        minimum = ttk.Entry(tools, textvariable=self._minimum, width=5,
                            style="App.TEntry")
        minimum.pack(side="left")
        minimum.bind("<Return>", lambda _e: self._on_filter_change())
        sort = ToggleCheck(tools, text="절약 용량순", variable=self._sort,
                           command=self._on_filter_change,
                           bg=COLOR_BG, fg=COLOR_BODY)
        sort.pack(side="left", padx=(12, 0))
        apply_btn = ttk.Button(tools, text="적용", style="ToolGhost.TButton",
                               command=self._on_filter_change)
        apply_btn.pack(side="left", padx=(8, 0))
        reset_btn = ttk.Button(tools, text="초기화", style="ToolGhost.TButton",
                               command=self._clear_filter)
        reset_btn.pack(side="left")

        # 결과가 한 페이지면 숨긴다.
        self._page_nav = tk.Frame(tools, bg=COLOR_BG)
        prev_btn = ttk.Button(self._page_nav, text="◀", width=3,
                              style="ToolGhost.TButton",
                              command=lambda: self._turn(-1))
        prev_btn.pack(side="left")
        tk.Label(self._page_nav, textvariable=self._page_text, bg=COLOR_BG,
                 fg=COLOR_BODY, font=(TEXT_MD, 10)).pack(side="left", padx=4)
        next_btn = ttk.Button(self._page_nav, text="▶", width=3,
                              style="ToolGhost.TButton",
                              command=lambda: self._turn(1))
        next_btn.pack(side="left")
        self._filter_widgets = [self._scope_combo, field, minimum, sort,
                                apply_btn, reset_btn, prev_btn, next_btn]

    def _build_metric_cards(self) -> None:
        row = tk.Frame(self.results_page, bg=COLOR_BG)
        row.grid(row=1, column=0, sticky="ew", padx=20, pady=(10, 0))
        self._metrics_row = row
        for column in range(4):
            row.columnconfigure(column, weight=1, uniform="metric")

        specs = (
            ("groups", "중복 그룹", "확정된 중복 묶음",
             COLOR_PRIMARY, COLOR_PRIMARY_SOFT),
            ("files", "중복 파일", "전체 사본 수",
             COLOR_TEAL, COLOR_TEAL_SOFT),
            ("reclaim", "정리 가능 용량", "삭제 예정 합계",
             COLOR_AMBER, COLOR_AMBER_SOFT),
            ("keep", "유지 파일", "보호 파일 포함",
             COLOR_GREEN, COLOR_GREEN_SOFT),
        )
        for index, (key, title, sub, accent, soft) in enumerate(specs):
            card = self._card(row)
            card.grid(row=0, column=index, sticky="nsew",
                      padx=(4 if index else 0, 4 if index < 3 else 0))

            body = tk.Frame(card.body, bg=COLOR_CARD)
            body.pack(fill="both", expand=True, padx=16, pady=(14, 12))

            icon = tk.Canvas(body, width=42, height=42, bg=COLOR_CARD,
                             highlightthickness=0)
            icon.pack(side="left", anchor="n", padx=(0, 12))
            self._draw_metric_icon(icon, key, accent, soft)

            text = tk.Frame(body, bg=COLOR_CARD)
            text.pack(side="left", fill="both", expand=True)
            tk.Label(text, text=title, bg=COLOR_CARD, fg=COLOR_MUTED,
                     font=(TEXT_MD, 10), anchor="w").pack(anchor="w")
            var = tk.StringVar(value="—")
            self.metric_vars[key] = var
            tk.Label(text, textvariable=var, bg=COLOR_CARD, fg=COLOR_TEXT,
                     font=(FONT_SB, 20, "bold"), anchor="w").pack(
                anchor="w", pady=(2, 0))
            tk.Label(text, text=sub, bg=COLOR_CARD, fg=COLOR_SUBTLE,
                     font=(TEXT_MD, 10), anchor="w").pack(anchor="w")

    def _draw_metric_icon(self, canvas: tk.Canvas, key: str,
                          accent: str, soft: str) -> None:
        canvas.create_oval(1, 1, 41, 41, fill=soft, outline="")
        if key == "groups":
            canvas.create_rectangle(10, 14, 25, 30, fill="#FFFFFF",
                                    outline=accent, width=2)
            canvas.create_rectangle(17, 10, 32, 26, fill=soft,
                                    outline=accent, width=2)
        elif key == "files":
            canvas.create_rectangle(13, 9, 27, 31, fill="#FFFFFF",
                                    outline=accent, width=2)
            canvas.create_polygon(23, 9, 27, 9, 27, 13,
                                  fill=soft, outline=accent)
            canvas.create_line(17, 16, 23, 16, fill=accent, width=2)
            canvas.create_line(17, 21, 23, 21, fill=accent, width=2)
            canvas.create_line(17, 26, 21, 26, fill=accent, width=2)
        elif key == "reclaim":
            canvas.create_oval(9, 9, 33, 33, fill="#FFFFFF",
                               outline=accent, width=2)
            canvas.create_line(16, 23, 21, 16, 26, 23,
                               fill=accent, width=2)
            canvas.create_line(21, 16, 21, 28, fill=accent, width=2)
        else:
            canvas.create_polygon(21, 8, 33, 14, 33, 22,
                                  21, 34, 9, 22, 9, 14,
                                  fill="#FFFFFF", outline=accent, width=2)
            canvas.create_line(15, 21, 19, 25, 27, 16,
                               fill=accent, width=2)

    def _build_results_toolbar(self) -> None:
        bar = tk.Frame(self.results_page, bg=COLOR_BG)
        bar.grid(row=2, column=0, sticky="ew", padx=24, pady=(10, 0))
        self._results_toolbar = bar

        left = tk.Frame(bar, bg=COLOR_BG)
        left.pack(side="left")
        tk.Label(left, text="유지 기준", bg=COLOR_BG, fg=COLOR_MUTED,
                 font=(TEXT_MD, 10)).pack(side="left", padx=(0, 8))
        self.keep_rule_combo = ttk.Combobox(
            left, textvariable=self._keep_rule_var,
            values=self._keep_rule_base_values, state="readonly",
            width=18, style="App.TCombobox")
        self.keep_rule_combo.pack(side="left")
        self.keep_rule_combo.bind("<<ComboboxSelected>>",
                                  self._on_keep_rule_change)
        tk.Label(left, text="더블클릭으로 유지 변경", bg=COLOR_BG,
                 fg=COLOR_SUBTLE, font=(TEXT_MD, 10)).pack(
            side="left", padx=(12, 0))

        right = tk.Frame(bar, bg=COLOR_BG)
        right.pack(side="right")
        self.delete_only_check = ToggleCheck(
            right, text="삭제 후보 그룹만", variable=self.delete_only_var,
            command=self._on_filter_change, bg=COLOR_BG, fg=COLOR_BODY)
        self.delete_only_check.pack(side="left", padx=(0, 10))
        self._expand_btn = ttk.Button(
            right, text="모두 펼치기", style="ToolGhost.TButton",
            command=self._expand_all)
        self._expand_btn.pack(side="left")
        self._collapse_btn = ttk.Button(
            right, text="모두 접기", style="ToolGhost.TButton",
            command=self._collapse_all)
        self._collapse_btn.pack(side="left", padx=(2, 0))

        self._review_widgets = [
            self.keep_rule_combo, self.delete_only_check,
            self._expand_btn, self._collapse_btn,
            *self._filter_widgets,
        ]

    def _build_tree_card(self) -> None:
        card = self._card(self.results_page)
        card.grid(row=3, column=0, sticky="nsew", padx=24, pady=(8, 0))
        card.columnconfigure(0, weight=1)
        card.rowconfigure(0, weight=1)

        self.tree_body = tk.Frame(card.body, bg=COLOR_CARD)
        self.tree_body.grid(row=0, column=0, sticky="nsew")
        self.tree_body.columnconfigure(0, weight=1)
        self.tree_body.rowconfigure(0, weight=1)

        columns = ("path", "kind", "size", "mtime", "plan")
        self.tree = ttk.Treeview(
            self.tree_body, columns=columns, show="tree headings",
            height=3, selectmode="browse")
        self.tree.heading("#0", text="그룹 · 파일 이름", anchor="w")
        self.tree.heading("path", text="위치 (폴더)", anchor="w")
        self.tree.heading("kind", text="종류", anchor="center")
        self.tree.heading("size", text="크기", anchor="e")
        self.tree.heading("mtime", text="수정일", anchor="center")
        self.tree.heading("plan", text="계획", anchor="center")
        self.tree.column("#0", width=380, minwidth=340, stretch=False)
        self.tree.column("path", width=268, minwidth=230, stretch=True,
                         anchor="w")
        self.tree.column("kind", width=64, minwidth=58, stretch=False,
                         anchor="center")
        self.tree.column("size", width=84, minwidth=78, stretch=False,
                         anchor="e")
        self.tree.column("mtime", width=124, minwidth=112, stretch=False,
                         anchor="center")
        self.tree.column("plan", width=88, minwidth=82, stretch=False,
                         anchor="center")
        self.tree.grid(row=0, column=0, sticky="nsew")

        vbar = ttk.Scrollbar(self.tree_body, orient="vertical",
                             command=self.tree.yview)
        vbar.grid(row=0, column=1, sticky="ns")
        self._tree_hbar = ttk.Scrollbar(
            self.tree_body, orient="horizontal", command=self.tree.xview)
        self._tree_hbar.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vbar.set,
                            xscrollcommand=self._on_tree_xscroll)

        self.tree.tag_configure("group", background=COLOR_GROUP_BG,
                                foreground=COLOR_BODY,
                                font=(TEXT_SB, 10, "bold"))
        self.tree.tag_configure("keep", background=COLOR_GREEN_SOFT,
                                foreground="#166534")
        self.tree.tag_configure("delete", background=COLOR_AMBER_SOFT,
                                foreground="#9A3412")

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_tree_context)
        self.tree.bind("<space>", self._on_tree_space)

        self._context_menu = tk.Menu(
            self.root, tearoff=0, bg=COLOR_CARD, fg=COLOR_TEXT,
            activebackground=COLOR_PRIMARY_SOFT,
            activeforeground=COLOR_TEXT, bd=1, relief="solid",
            font=(TEXT_MD, 10))
        self._context_menu.add_command(
            label="이 파일을 유지", command=self._context_make_keeper)
        self._context_menu.add_command(
            label="미리보기 및 사본 비교", command=lambda: review_tools.compare(self))
        self._context_menu.add_command(label="폴더 열기", command=self._context_open_folder)
        self._context_menu.add_command(
            label="경로 복사", command=self._context_copy_path)

        self._build_overlays()

    def _build_overlays(self) -> None:
        # 로딩 오버레이
        self.loading_overlay = tk.Frame(self.tree_body, bg=COLOR_CARD)
        self.loading_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.loading_overlay.place_forget()
        load_inner = tk.Frame(self.loading_overlay, bg=COLOR_CARD)
        load_inner.place(relx=0.5, rely=0.5, anchor="center")
        load_art = tk.Canvas(load_inner, width=68, height=68, bg=COLOR_CARD,
                             highlightthickness=0)
        load_art.pack()
        load_art.create_oval(4, 4, 64, 64, fill=COLOR_PRIMARY_SOFT,
                             outline="")
        load_art.create_oval(18, 18, 50, 50, outline=COLOR_PRIMARY,
                             width=3)
        load_art.create_line(45, 45, 58, 58, fill=COLOR_PRIMARY, width=4)
        tk.Label(load_inner, text="중복 파일을 검사하고 있습니다",
                 bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 15, "bold")).pack(pady=(10, 2))
        self._loading_phase_var = tk.StringVar(
            value="파일 크기와 해시를 비교하는 중...")
        tk.Label(load_inner, textvariable=self._loading_phase_var,
                 bg=COLOR_CARD, fg=COLOR_MUTED,
                 font=(TEXT_MD, 10)).pack()
        self._metrics_live = tk.StringVar()
        ttk.Label(load_inner,textvariable=self._metrics_live, wraplength=600).pack()
        self._loading_bar = ttk.Progressbar(
            load_inner, mode="indeterminate", length=260,
            style="App.Horizontal.TProgressbar")
        self._loading_bar.pack(pady=(14, 2))

        # 빈 상태 오버레이
        self.empty_overlay = tk.Frame(self.tree_body, bg=COLOR_CARD)
        self.empty_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.empty_overlay.place_forget()
        empty_inner = tk.Frame(self.empty_overlay, bg=COLOR_CARD)
        empty_inner.place(relx=0.5, rely=0.5, anchor="center")
        empty_art = tk.Canvas(empty_inner, width=64, height=64,
                              bg=COLOR_CARD, highlightthickness=0)
        empty_art.pack()
        empty_art.create_oval(4, 4, 60, 60, fill=COLOR_TEAL_SOFT,
                              outline="")
        empty_art.create_oval(15, 15, 49, 49, fill=COLOR_TEAL,
                              outline="")
        empty_art.create_line(24, 33, 31, 40, 44, 26,
                              fill="#FFFFFF", width=4)
        self._empty_title_var = tk.StringVar(value="중복 파일이 없습니다")
        self._empty_desc_var = tk.StringVar(value="")
        tk.Label(empty_inner, textvariable=self._empty_title_var,
                 bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 15, "bold")).pack(pady=(8, 2))
        tk.Label(empty_inner, textvariable=self._empty_desc_var,
                 bg=COLOR_CARD, fg=COLOR_MUTED, font=(TEXT_MD, 10),
                 justify="center", wraplength=420).pack()
        self._empty_action = ttk.Button(
            empty_inner, text="다른 폴더 검사", style="Secondary.TButton",
            command=self._on_empty_action)
        self._empty_action.pack(pady=(10, 0))

    def _build_results_action_bar(self) -> None:
        bar = self._card(self.results_page)
        bar.grid(row=4, column=0, sticky="ew", padx=24, pady=(8, 16))
        bar.columnconfigure(0, weight=1)

        left = tk.Frame(bar.body, bg=COLOR_CARD)
        left.grid(row=0, column=0, sticky="w", padx=16, pady=12)
        self._target_dot = tk.Canvas(left, width=10, height=10,
                                     bg=COLOR_CARD, highlightthickness=0)
        self._target_dot.pack(side="left", padx=(0, 8))
        self._target_dot_id = self._target_dot.create_oval(
            1, 1, 9, 9, fill=COLOR_AMBER, outline="")
        self._target_summary_var = tk.StringVar(
            value="삭제 예정 파일이 없습니다")
        tk.Label(left, textvariable=self._target_summary_var,
                 bg=COLOR_CARD, fg=COLOR_BODY,
                 font=(TEXT_SB, 10, "bold")).pack(side="left")
        self._pick_buttons = []
        for text, mode in (("이 페이지 선택", "page"),
                           ("검색 결과 선택", "match"),
                           ("선택 해제", "clear")):
            btn = ttk.Button(left, text=text, style="Ghost.TButton",
                             command=lambda m=mode: self._pick(m))
            btn.pack(side="left", padx=(10 if mode == "page" else 0, 0))
            self._pick_buttons.append(btn)
        self._review_widgets.extend(self._pick_buttons)

        right = tk.Frame(bar.body, bg=COLOR_CARD)
        right.grid(row=0, column=1, sticky="e", padx=16, pady=10)
        self._buttons["vault"] = ttk.Button(right,text="선택 격리", command=lambda: self.on_delete(True))
        self._buttons["vault"].pack(side="left",padx=4)
        self._buttons["export"] = ttk.Button(
            right, text="CSV 저장", style="Secondary.TButton",
            command=self.on_export_csv, state="disabled")
        self._buttons["export"].pack(side="left", padx=(0, 8))
        self._buttons["delete"] = ttk.Button(
            right, text="삭제할 파일 없음", style="Danger.TButton",
            command=self.on_delete, state="disabled")
        self._buttons["delete"].pack(side="left")

    # ------------------------------------------------------------------
    # 상태줄 / 로그 서랍
    # ------------------------------------------------------------------
    def _build_status_bar(self) -> None:
        tk.Frame(self.root, bg=COLOR_BORDER, height=1).grid(
            row=4, column=0, sticky="ew")
        bar = tk.Frame(self.root, bg=COLOR_CARD)
        bar.grid(row=5, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)

        left = tk.Frame(bar, bg=COLOR_CARD)
        left.grid(row=0, column=0, sticky="w", padx=20, pady=7)
        self._status_dot = tk.Canvas(left, width=8, height=8,
                                     bg=COLOR_CARD, highlightthickness=0)
        self._status_dot.pack(side="left", padx=(0, 8))
        self._status_dot_id = self._status_dot.create_oval(
            1, 1, 7, 7, fill=COLOR_DISABLED, outline="")
        tk.Label(left, textvariable=self.status_var, bg=COLOR_CARD,
                 fg=COLOR_MUTED, font=(FONT_PATH, 10), anchor="w").pack(
            side="left")

        self._progress_frame = tk.Frame(bar, bg=COLOR_CARD)
        self._progress_frame.grid(row=0, column=1, sticky="e", padx=(0, 12))
        self.progress_bar = ttk.Progressbar(
            self._progress_frame, mode="indeterminate", length=160,
            style="App.Horizontal.TProgressbar")
        self.progress_bar.pack(side="left")
        self._progress_text_var = tk.StringVar(value="")
        tk.Label(self._progress_frame, textvariable=self._progress_text_var,
                 bg=COLOR_CARD, fg=COLOR_SUBTLE, font=(TEXT_MD, 10),
                 width=9, anchor="e").pack(side="left", padx=(8, 0))
        self._progress_frame.grid_remove()

        right = tk.Frame(bar, bg=COLOR_CARD)
        right.grid(row=0, column=2, sticky="e", padx=(0, 20), pady=4)
        self.pause_btn = ttk.Button(right,text="일시정지",command=self.toggle_pause)
        self._buttons["stop"] = ttk.Button(
            right, text="중지", style="Stop.TButton", state="disabled",
            command=self.on_stop)
        self._buttons["stop"].pack(side="left", padx=(0, 8))
        self._log_toggle_btn = tk.Button(
            right, text="상세 로그 ▾", command=self._toggle_log,
            bg=COLOR_CARD, fg=COLOR_MUTED, activebackground="#F5F7FA",
            activeforeground=COLOR_TEXT, relief="flat", bd=0,
            highlightthickness=0, font=(TEXT_MD, 10), cursor="hand2",
            padx=8, pady=5)
        self._log_toggle_btn.pack(side="left")
        self._bind_hover(self._log_toggle_btn, COLOR_CARD, "#F5F7FA",
                         COLOR_MUTED, COLOR_TEXT)

    def _build_log_drawer(self) -> None:
        self.log_drawer = self._card(self.root)
        self.log_drawer.grid(row=3, column=0, sticky="ew",
                             padx=16, pady=(0, 8))
        self.log_drawer.columnconfigure(0, weight=1)

        head = tk.Frame(self.log_drawer.body, bg=COLOR_CARD)
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(9, 5))
        head.columnconfigure(0, weight=1)
        tk.Label(head, text="상세 로그", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(TEXT_SB, 10, "bold")).grid(row=0, column=0, sticky="w")
        right = tk.Frame(head, bg=COLOR_CARD)
        right.grid(row=0, column=1, sticky="e")
        ttk.Button(right, text="지우기", style="Ghost.TButton",
                   command=self._clear_log).pack(side="left")
        ttk.Button(right, text="닫기", style="Ghost.TButton",
                   command=self._close_log).pack(side="left")

        self.log = scrolledtext.ScrolledText(
            self.log_drawer.body, height=5, state="disabled", wrap="word",
            bg="#F7F9FC", fg=COLOR_BODY, insertbackground=COLOR_TEXT,
            relief="flat", bd=0, font=(FONT_PATH, 10), padx=10, pady=8,
            selectbackground=COLOR_PRIMARY, selectforeground="#FFFFFF")
        self.log.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
        self.log_drawer.grid_remove()

    def _set_status_dot(self, color: str) -> None:
        try:
            self._status_dot.itemconfigure(self._status_dot_id, fill=color)
        except tk.TclError:
            pass

    def _set_log_visible(self, visible: bool) -> None:
        self._log_visible = visible
        if visible:
            self.log_drawer.grid()
            self._log_toggle_btn.configure(text="상세 로그 ▴")
        else:
            self.log_drawer.grid_remove()
            self._log_toggle_btn.configure(text="상세 로그 ▾")
        self._sync_results_density()

    def _sync_results_density(self) -> None:
        """로그를 열면 결과 표에 공간을 주기 위해 요약/필터를 접는다."""
        metrics = getattr(self, "_metrics_row", None)
        toolbar = getattr(self, "_results_toolbar", None)
        if metrics is None or toolbar is None:
            return
        if self._log_visible:
            metrics.grid_remove()
            toolbar.grid_remove()
        else:
            metrics.grid()
            toolbar.grid()

    def _toggle_log(self) -> None:
        self._set_log_visible(not self._log_visible)

    def _close_log(self) -> None:
        self._set_log_visible(False)

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-o>", self._shortcut_select_dir)
        self.root.bind("<F5>", self._shortcut_find)
        self.root.bind("<Control-s>", self._shortcut_export)
        self.root.bind("<Control-l>", lambda _e: self._toggle_log())
        self.root.bind("<F1>", lambda _e: self._show_help())

    def _shortcut_select_dir(self, _event=None) -> None:
        if not self._busy:
            self.on_select_dir()

    def _shortcut_find(self, _event=None) -> None:
        if not self._busy:
            self.on_find()

    def _shortcut_export(self, _event=None) -> None:
        if not self._busy and self.plan:
            self.on_export_csv()

    def _show_help(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("사용 방법")
        win.configure(bg=COLOR_CARD)
        win.transient(self.root)
        win.resizable(False, False)
        win.geometry(self._center_geometry(740, 680))
        win.grab_set()

        header = tk.Frame(win, bg=COLOR_CARD)
        header.pack(fill="x")
        tk.Label(header, text="사용 방법", bg=COLOR_CARD, fg=COLOR_TEXT,
                 font=(FONT_SB, 19, "bold")).pack(
            anchor="w", padx=24, pady=(20, 0))
        tk.Label(header,
                 text=(f"중복 파일을 안전하게 정리하는 방법  ·  "
                       f"v{APP_VERSION}"),
                 bg=COLOR_CARD, fg=COLOR_MUTED,
                 font=(TEXT_MD, 10)).pack(anchor="w", padx=24, pady=(3, 16))
        tk.Frame(header, bg=COLOR_BORDER, height=1).pack(fill="x")

        body = tk.Frame(win, bg=COLOR_CARD)
        body.pack(fill="both", expand=True, padx=22, pady=(14, 0))
        text = tk.Text(body, wrap="word", bg=COLOR_CARD, fg=COLOR_BODY,
                       relief="flat", bd=0, font=(TEXT_MD, 10),
                       padx=2, pady=2, cursor="arrow")
        scroll = ttk.Scrollbar(body, orient="vertical",
                               command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        text.tag_configure("h", font=(FONT_SB, 13, "bold"),
                           foreground=COLOR_TEXT, spacing1=14,
                           spacing3=4)
        text.tag_configure("b", font=(TEXT_SB, 10, "bold"),
                           foreground=COLOR_TEXT)
        text.tag_configure("body", font=(TEXT_MD, 10), foreground=COLOR_BODY,
                           spacing3=4)
        text.tag_configure("warn", font=(TEXT_SB, 10, "bold"),
                           foreground=COLOR_AMBER)

        def add(text_value: str, tag: str = "body") -> None:
            text.insert("end", text_value + "\n", tag)

        add("1  폴더 선택", "h")
        add("검사할 폴더나 드라이브를 고릅니다. 다운로드·사진·문서 같은 "
            "빠른 선택을 사용해도 됩니다.")
        add("2  중복 검사", "h")
        add("파일 크기 → 부분 해시 → 전체 SHA-256 순으로 비교합니다. "
            "0바이트 파일과 하드링크는 중복에서 제외됩니다.")
        add("3  결과 검토", "h")
        add("그룹마다 한 개의 파일만 유지됩니다. 기본값은 수정일이 가장 "
            "최신인 파일입니다.")
        add("•  '계획' 열을 클릭하거나 행을 더블클릭하면 유지할 파일을 "
            "바꿀 수 있습니다.", "body")
        add("•  '유지 기준'에서 최신·오래된·짧은 경로 규칙을 한 번에 "
            "적용할 수 있습니다.", "body")
        add("•  '비교할 폴더'에 다른 드라이브/파티션 폴더를 여러 개 추가하면, "
            "기본은 폴더 간 비교이며 병렬 통합 검사는 내부 사본도 포함합니다. 위 '검사할 폴더'가 1순위이고 "
            "목록 순서대로 2·3…순위이며, 기본으로 순위가 높은 폴더의 파일을 "
            "남깁니다('↑ 위로'로 순서 변경). '순위 낮은 폴더 파일 유지'로 "
            "반대로 바꿀 수도 있습니다.", "body")
        add("•  삭제 예정 행은 주황색, 유지 행은 초록색으로 표시됩니다.", "body")
        add("4  삭제", "h")
        add("확인 창에서 대상과 용량을 다시 확인한 뒤 삭제합니다. "
            "삭제 직전에 유지 파일과 각 대상의 SHA-256을 다시 대조하며, "
            "유지 파일이 사라졌거나 내용이 바뀐 그룹은 자동으로 보류합니다.")
        add("안전 장치", "h")
        add("•  모든 비교는 파일 내용 해시(SHA-256)로 확정합니다.", "body")
        add("•  삭제는 그룹당 정확히 한 개의 유지 파일이 있을 때만 진행됩니다.", "body")
        add("•  하드링크와 0바이트 파일은 용량 절감 효과가 없어 제외합니다.", "body")
        add("•  기본으로 휴지통에 보냅니다. 휴지통이 없는 드라이브(USB·네트워크)의 "
            "파일은 건너뜁니다. 옵션을 끄면 복구할 수 없는 완전 삭제입니다.",
            "warn")
        add("•  지우기 직전에 그룹마다 유지 파일이 그대로 있는지 다시 확인합니다.",
            "body")
        add("•  Windows·Program Files·AppData 같은 시스템 폴더와 .git, "
            "node_modules 같은 개발 폴더는 검사하지도 지우지도 않습니다.", "body")
        add("•  OneDrive '온라인 전용' 파일은 내려받지 않도록 건너뜁니다.", "body")
        add("•  지우거나 건너뛴 파일은 삭제 기록 CSV로 남습니다.", "body")
        add("단축키", "h")
        add("Ctrl+O 폴더 선택   ·   F5 검사 시작   ·   Ctrl+S CSV 저장   ·   "
            "Ctrl+L 로그   ·   F1 도움말", "body")

        text.configure(state="disabled")

        footer = tk.Frame(win, bg=COLOR_CARD)
        footer.pack(fill="x", padx=22, pady=(10, 16))
        ttk.Button(footer, text="확인", style="Primary.TButton",
                   command=win.destroy).pack(side="right")
        ttk.Button(footer, text="상세 로그 보기", style="Secondary.TButton",
                   command=lambda: (win.destroy(), self._set_log_visible(True))
                   ).pack(side="right", padx=(0, 8))
        win.bind("<Escape>", lambda _e: win.destroy())
        win.focus_set()

    def _center_geometry(self, width: int, height: int) -> str:
        self.root.update_idletasks()
        root_w = self.root.winfo_width()
        root_h = self.root.winfo_height()
        root_x = self.root.winfo_rootx()
        root_y = self.root.winfo_rooty()
        if root_w <= 1 or root_h <= 1:
            # 메인 창이 아직 매핑되기 전이면 요청한 geometry 문자열을 사용한다.
            try:
                size, x, y = self.root.geometry().split("+")
                root_w, root_h = (int(v) for v in size.split("x"))
                root_x, root_y = int(x), int(y)
            except (ValueError, tk.TclError):
                root_w = self.root.winfo_screenwidth()
                root_h = self.root.winfo_screenheight()
                root_x = root_y = 0
        x = root_x + max(0, (root_w - width) // 2)
        y = root_y + max(0, (root_h - height) // 2)
        return f"{width}x{height}+{x}+{y}"

    # ------------------------------------------------------------------
    # 로그 / 상태
    # ------------------------------------------------------------------
    def _log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", str(text).rstrip("\n") + "\n")
        line_count = int(self.log.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            # 오래된 줄을 잘라내 로그 위젯이 무한히 커지지 않게 한다.
            self.log.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _log_failures(self, failures, total_failed: int, title: str) -> None:
        for path, msg in failures[:FAILURE_LOG_PREVIEW]:
            self._log(f"  [{title}] {path} - {msg}")
        if total_failed > FAILURE_LOG_PREVIEW:
            self._log(f"  … 외 {total_failed - FAILURE_LOG_PREVIEW:,}건 실패 "
                      f"({title} 항목은 로그에 모두 표시하지 않습니다)")

    # ------------------------------------------------------------------
    # 화면 전환 / 상태 오버레이
    # ------------------------------------------------------------------
    def _show_start(self) -> None:
        self.start_page.tkraise()
        try:
            self.start_canvas.yview_moveto(0)
        except tk.TclError:
            pass
        self._set_step(1)
        self._update_folder_display()
        self._refresh_action_buttons()

    def _show_results(self, step: int = 3) -> None:
        self.results_page.tkraise()
        self._set_step(step)

    def _set_folder(self, path: str) -> None:
        if not path:
            return
        self.selected_dir.set(os.path.normpath(path))
        self._update_folder_display()
        self._refresh_action_buttons()
        self.status_var.set("폴더 선택됨 · 중복 파일 찾기를 실행하세요")
        self._set_status_dot(COLOR_PRIMARY)

    def _update_folder_display(self) -> None:
        path = self.selected_dir.get().strip()
        if path:
            self._path_label.configure(text=path, fg=COLOR_TEXT)
        else:
            self._path_label.configure(
                text="아직 폴더를 선택하지 않았습니다", fg=COLOR_SUBTLE)

    def _set_results_folder(self, text: str) -> None:
        self._results_folder_label.configure(text=text)

    def _set_metrics_loading(self) -> None:
        for var in self.metric_vars.values():
            var.set("—")
        self._target_summary_var.set("검사 중...")
        self._target_dot.itemconfigure(self._target_dot_id,
                                       fill=COLOR_DISABLED)

    def _set_review_enabled(self, enabled: bool) -> None:
        combo_state = "readonly" if enabled else "disabled"
        button_state = "normal" if enabled else "disabled"
        for widget in self._review_widgets:
            if isinstance(widget, ttk.Combobox):
                widget.configure(state=combo_state)
            elif isinstance(widget, ToggleCheck):
                widget.set_enabled(enabled)
            else:
                widget.configure(state=button_state)

    def _show_loading(self, message: str) -> None:
        self._loading_phase_var.set(message)
        self._hide_empty()
        self.loading_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.loading_overlay.lift()
        try:
            self._loading_bar.stop()
            self._loading_bar.configure(mode="indeterminate")
            self._loading_bar.start(14)
        except tk.TclError:
            pass

    def _hide_loading(self) -> None:
        try:
            self._loading_bar.stop()
        except tk.TclError:
            pass
        self.loading_overlay.place_forget()

    def _set_loading_progress(self, percent: float | None) -> None:
        """오버레이 진행 막대를 상태줄과 같은 단계로 맞춘다."""
        try:
            if percent is None:
                if str(self._loading_bar.cget("mode")) != "indeterminate":
                    self._loading_bar.configure(mode="indeterminate")
                    self._loading_bar.start(14)
            else:
                self._loading_bar.stop()
                self._loading_bar.configure(mode="determinate")
                self._loading_bar["value"] = max(0.0, min(100.0, percent))
        except tk.TclError:
            pass

    def _show_empty(self, kind: str, message: str = "") -> None:
        if kind == "filtered":
            title = "삭제 예정 파일이 없습니다"
            desc = "필터를 해제하면 전체 결과를 볼 수 있습니다."
            action = "필터 해제"
            style = "Secondary.TButton"
            command = self._clear_filter
        elif kind == "done":
            title = "정리가 완료되었습니다"
            desc = message or "남은 중복 파일이 없습니다."
            action = "새 검사"
            style = "Primary.TButton"
            command = self._show_start
        else:
            title = "중복 파일이 없습니다"
            desc = message or "선택한 폴더에서 내용이 완전히 같은 파일을 찾지 못했습니다."
            action = "다른 폴더 검사"
            style = "Primary.TButton"
            command = self._show_start
        self._empty_title_var.set(title)
        self._empty_desc_var.set(desc)
        self._empty_action.configure(text=action, style=style)
        self._empty_action_command = command
        self._hide_loading()
        self.empty_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.empty_overlay.lift()

    def _hide_empty(self) -> None:
        self.empty_overlay.place_forget()

    def _on_empty_action(self) -> None:
        if self._empty_action_command is not None:
            self._empty_action_command()

    def _reset_review(self):
        self._scope.set("전체 유형")
        self._minimum.set("0")
        self._query.set("")
        self._sort.set(False)
        self.delete_only_var.set(False)
        self._picked.clear()
        self._page = 0
        self._filters = ("전체 유형", "", 0, False)

    def _clear_filter(self) -> None:
        if not self._busy:
            self._reset_review()
            self._show_plan()

    def _pick(self, mode):
        if self._busy:
            return
        if mode == "clear":
            self._picked.clear()
        else:
            ids = self._matching if mode == "match" else {cid for cid, _ in self._tree_ops}
            self._picked.update(cid for cid in ids if any(not i.keep for i in self._all_groups[cid]))
        self._show_plan()

    def _chosen(self):
        return [it for it in self.plan if it.cluster_id in self._picked]

    def _mark(self, cid):
        return "☑ " if cid in self._picked else "☐ "


    def _show_progress(self) -> None:
        self._progress_frame.grid()
        self._set_progress_indeterminate()

    def _hide_progress(self) -> None:
        try:
            self.progress_bar.stop()
        except tk.TclError:
            pass
        self.progress_bar.configure(mode="determinate")
        self.progress_bar["value"] = 0
        self._progress_text_var.set("")
        self._progress_frame.grid_remove()

    def _set_progress_indeterminate(self) -> None:
        try:
            self.progress_bar.stop()
        except tk.TclError:
            pass
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(14)
        self._progress_text_var.set("진행 중")

    def _set_progress_value(self, percent: float, text: str = "") -> None:
        try:
            self.progress_bar.stop()
        except tk.TclError:
            pass
        self.progress_bar.configure(mode="determinate")
        self.progress_bar["value"] = max(0.0, min(100.0, percent))
        self._progress_text_var.set(text or f"{percent:.0f}%")

    # ------------------------------------------------------------------
    # 작업 실행 프레임
    # ------------------------------------------------------------------
    def _start_task(self, label: str, worker, *, on_message=None,
                    on_done=None) -> None:
        if self._busy:
            self._log(f"[무시] 이미 '{self._task_label}' 작업이 실행 중입니다.")
            return
        self._busy = True
        self._had_error = False
        self._task_label = label
        self._phase = None
        self._task_start = time.perf_counter()
        monitoring.reset()
        self._tick_metrics(self._task_start)
        self._task_info = (on_message, on_done)
        self._queue = queue.Queue()
        self._cancel = core.CancelToken()
        if label == "중복 찾기":
            self.pause_btn.configure(text="일시정지",state="normal")
            self.pause_btn.pack(side="left",before=self._buttons["stop"])

        for name, btn in self._buttons.items():
            btn.configure(state="normal" if name == "stop" else "disabled")
        self._set_review_enabled(False)
        self._show_progress()
        self._set_status_dot(COLOR_PRIMARY)

        self._log(f"▶ {label} 시작")
        self.status_var.set(f"{label} 준비 중...")

        q, cancel = self._queue, self._cancel
        self._worker = threading.Thread(
            target=self._run_worker, args=(worker, q, cancel), daemon=True)
        self._worker.start()
        self.root.after(POLL_INTERVAL_MS, self._poll)

    def _run_worker(self, worker, q: queue.Queue,
                    cancel: core.CancelToken) -> None:
        try:
            result = worker(q, cancel)
        except Exception as exc:                      # noqa: BLE001
            q.put(("__error__", exc, traceback.format_exc()))
        else:
            q.put(("__done__", result))
        finally:
            # 무슨 일이 있어도 UI 잠금이 풀리도록 반드시 마지막에 넣는다.
            q.put(("__finish__",))

    def _poll(self) -> None:
        q = self._queue
        if q is None:
            return
        on_message, on_done = self._task_info or (None, None)
        finished = False

        while True:
            try:
                msg = q.get_nowait()
            except queue.Empty:
                break

            tag = msg[0]
            if tag == "__finish__":
                finished = True
            elif tag == "__done__":
                if on_done is not None:
                    try:
                        on_done(msg[1])
                    except Exception:                 # noqa: BLE001
                        self._had_error = True
                        self._log("[오류] 결과 처리 중 예외:\n"
                                  + traceback.format_exc())
            elif tag == "__error__":
                exc, tb = msg[1], msg[2]
                self._had_error = True
                self._log(f"[오류] {type(exc).__name__}: {exc}")
                self._log(tb.rstrip())
                self._set_status_dot(COLOR_RED)
                self._set_log_visible(True)
                self.status_var.set("오류 발생 · 상세 로그를 확인하세요")
                messagebox.showerror(
                    "오류", f"{self._task_label} 중 오류가 발생했습니다.\n\n{exc}",
                    parent=self.root)
                if self._task_label in ("중복 찾기", "CSV 불러오기"):
                    self._hide_loading()
                    self._show_start()
            else:
                if on_message is not None:
                    try:
                        on_message(tag, msg[1] if len(msg) == 2 else msg[1:])
                    except Exception:                 # noqa: BLE001
                        self._log("[오류] 진행 메시지 처리 중 예외:\n"
                                  + traceback.format_exc())

        if finished:
            label = self._task_label
            self._task_info = None
            self._queue = None
            self._cancel = None
            self._worker = None
            self._busy = False
            self.pause_btn.pack_forget()
            for name, btn in self._buttons.items():
                btn.configure(state="disabled" if name == "stop" else "normal")
            self._set_review_enabled(True)
            self._hide_progress()
            self._hide_loading()
            self._refresh_action_buttons()
            if self._had_error:
                self._set_status_dot(COLOR_RED)
            elif self.plan:
                self._set_status_dot(COLOR_GREEN)
            else:
                self._set_status_dot(COLOR_DISABLED)
            self._log(f"■ {label} 종료")
            if self._closing:
                self.root.destroy()
        else:
            self.root.after(POLL_INTERVAL_MS, self._poll)

    def _refresh_action_buttons(self) -> None:
        if self._busy:
            return
        path = self.selected_dir.get().strip()
        has_dir = bool(path) and os.path.isdir(path)
        for key in ("find", "empty", "rescan"):
            if key in self._buttons:
                self._buttons[key].configure(
                    state="normal" if has_dir else "disabled")
        if hasattr(self, "_find_hint"):
            if has_dir:
                self._find_hint.pack_forget()
            elif not self._find_hint.winfo_manager():
                self._find_hint.pack(side="left", padx=(12, 0))
        if "new_search" in self._buttons:
            self._buttons["new_search"].configure(state="normal")
        if "load" in self._buttons:
            self._buttons["load"].configure(state="normal")
        if "dir" in self._buttons:
            self._buttons["dir"].configure(state="normal")
        if "stop" in self._buttons:
            self._buttons["stop"].configure(state="disabled")

        view = self._buttons.get("view_results")
        if view is not None:
            if self.plan:
                if not view.winfo_manager():
                    view.pack(side="right")
                view.configure(state="normal")
            else:
                view.pack_forget()
        self._set_review_enabled(bool(self.plan))
        self._update_summary()

    def _update_summary(self) -> None:
        groups = len({it.cluster_id for it in self.plan})
        files = len(self.plan)
        targets = [it for it in self.plan if not it.keep]
        reclaim = sum(it.size for it in targets)
        keeps = sum(1 for it in self.plan if it.keep)

        if self.metric_vars:
            self.metric_vars["groups"].set(f"{groups:,}")
            self.metric_vars["files"].set(f"{files:,}")
            self.metric_vars["reclaim"].set(
                core.human_size(reclaim) if reclaim else "0 B")
            self.metric_vars["keep"].set(f"{keeps:,}")

        targets = [it for it in targets if it.cluster_id in self._picked]
        reclaim = sum(it.size for it in targets)
        self._selection.set(f"선택 {len(self._picked):,}그룹 · {len(targets):,}개")
        if hasattr(self, "_target_summary_var"):
            if targets:
                self._target_summary_var.set(
                    f"선택 {len(self._picked):,}그룹 · 삭제 {len(targets):,}개 · "
                    f"{core.human_size(reclaim)}")
                self._target_dot.itemconfigure(
                    self._target_dot_id, fill=COLOR_AMBER)
            else:
                self._target_summary_var.set("그룹 제목을 눌러 지울 그룹을 고르세요")
                self._target_dot.itemconfigure(
                    self._target_dot_id, fill=COLOR_DISABLED)

        if self._busy:
            return
        self._buttons["vault"].configure(state="normal" if targets else "disabled")
        delete_btn = self._buttons.get("delete")
        if delete_btn is not None:
            if targets:
                delete_btn.configure(
                    text=f"중복 파일 삭제 ({len(targets):,})", state="normal")
            else:
                delete_btn.configure(text="그룹 선택 필요", state="disabled")
        export_btn = self._buttons.get("export")
        if export_btn is not None:
            export_btn.configure(state="normal" if self.plan else "disabled")

    def toggle_pause(self):
        if not self._cancel or self._task_label != "중복 찾기":
            return
        if self._cancel.running.is_set():
            self._cancel.pause()
            self.pause_btn.configure(text="계속하기")
            self.status_var.set("일시정지 · 계속하기를 누르면 검사를 재개합니다")
        else:
            self._cancel.resume()
            self.pause_btn.configure(text="일시정지")

    def save_preferences(self):
        try:
            features.save(self)
        except (OSError, ValueError) as exc:
            self._log(f"설정 저장 실패 · {exc}")

    def on_stop(self) -> None:
        if self._cancel is not None:
            self._cancel.cancel()
            self._log("중지 요청됨 - 현재 파일 처리가 끝나는 즉시 멈춥니다.")
            self._buttons["stop"].configure(state="disabled")
            self.status_var.set("중지 요청됨 · 현재 작업을 정리하는 중...")
            self._set_status_dot(COLOR_AMBER)

    def on_close(self) -> None:
        self.save_preferences()
        if not self._busy:
            self.root.destroy()
            return
        if self._closing:
            # 두 번째로 닫으면 기다리지 않고 바로 닫는다.
            self.root.destroy()
            return
        if not messagebox.askyesno(
                "종료",
                "작업이 실행 중입니다.\n중지하고 종료할까요?\n\n"
                "지금 처리 중인 파일까지 마무리하고 기록을 남긴 뒤 닫습니다.",
                parent=self.root):
            return
        self._closing = True
        if self._cancel is not None:
            self._cancel.cancel()
        self.status_var.set("작업을 정리한 뒤 종료합니다...")

    # ------------------------------------------------------------------
    # 진행 상황 표시
    # ------------------------------------------------------------------
    def _on_task_message(self, tag: str, payload) -> None:
        if tag == "progress":
            self._render_progress(payload)
        elif tag == "log":
            self._log(str(payload))

    def _render_progress(self, p: core.Progress) -> None:
        elapsed = time.perf_counter() - self._task_start
        if p.phase == "scan":
            self._set_progress_indeterminate()
            self._set_loading_progress(None)
            self._loading_phase_var.set(
                f"파일을 찾는 중... {p.done:,}개 발견" + ("\n" + p.message if p.message else ""))
            self.status_var.set(
                f"1단계 · 파일 스캔 중... {p.done:,}개 발견 "
                f"· 경과 {_fmt_seconds(elapsed)}")
            return

        if p.phase in ("partial", "hash"):
            label = ("2단계 · 부분 해시" if p.phase == "partial"
                     else "3단계 · 전체 해시")
            pct = (p.done / p.total * 100) if p.total else 0.0
            if self._phase != p.phase:
                self._phase = p.phase
                self._phase_start = time.perf_counter()
                self._phase_first = p.done
            duration = time.perf_counter() - self._phase_start
            rate = (p.done - self._phase_first) / max(.001, duration)
            eta = ""
            if p.total and 0 < p.done < p.total and rate and duration >= 1:
                eta = f" · 남은 시간 약 {_fmt_seconds((p.total - p.done) / rate)}"
            self._set_progress_value(pct)
            self._set_loading_progress(pct)
            self._loading_phase_var.set(
                f"{label} 비교 중... {p.done:,}/{p.total:,}" + ("\n" + p.message if p.message else ""))
            self.status_var.set(
                f"{label} {p.done:,}/{p.total:,} ({pct:.1f}%) "
                f"· 경과 {_fmt_seconds(elapsed)}{eta}")
            return

        if p.total:
            pct = p.done / p.total * 100
            extra = f" · {p.message}" if p.message else ""
            label = self._task_label
            action = self._delete_action
            if p.phase == "verify":
                label = f"{action} 전 검증"
            elif p.phase == "delete":
                label = f"파일 {action}"
            elif p.phase == "verify_delete":
                label = f"검증 후 {action}"
            self._set_progress_value(pct)
            self._set_loading_progress(pct)
            self.status_var.set(
                f"{label} {p.done:,}/{p.total:,} ({pct:.1f}%)"
                f"{extra} · 경과 {_fmt_seconds(elapsed)}")
        else:
            self._set_progress_indeterminate()
            self._set_loading_progress(None)
            self.status_var.set(
                f"{self._task_label} {p.done:,}건 · 경과 {_fmt_seconds(elapsed)}")

    # ------------------------------------------------------------------
    # 폴더 선택
    # ------------------------------------------------------------------
    def on_select_dir(self) -> None:
        d = filedialog.askdirectory(
            title="검사할 폴더 또는 드라이브 선택", parent=self.root)
        if d:
            self._set_folder(d)

    def _require_dir(self) -> str | None:
        d = self.selected_dir.get().strip()
        if not d or not os.path.isdir(d):
            messagebox.showwarning(
                "알림", "먼저 폴더/드라이브를 선택하세요.", parent=self.root)
            return None
        if not self._allowed_root(d):
            return None
        return d

    def _allowed_root(self, path: str) -> bool:
        """시스템·프로그램 폴더처럼 검사하면 안 되는 곳이면 알리고 False."""
        reason = core.check_scan_root(path)
        if reason:
            messagebox.showwarning(
                "검사할 수 없는 폴더", f"{path}\n\n{reason}", parent=self.root)
            return False
        return True

    # ------------------------------------------------------------------
    # 중복 찾기
    # ------------------------------------------------------------------
    def _clear_history(self) -> None:
        if self._busy:
            return
        size = state.history_size()
        if not size:
            messagebox.showinfo("검사 기록", "지울 검사 기록이 없습니다.",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                "검사 기록 지우기",
                f"검사 기록({core.human_size(size)})을 지울까요?\n\n"
                "검사한 파일 경로와 해시, 중단된 검사 정보가 지워집니다. "
                "다음 검사는 처음부터 해시를 계산합니다. 파일은 지우지 않습니다.",
                parent=self.root):
            return
        failed = state.clear_history()
        if failed:
            messagebox.showwarning(
                "검사 기록 지우기",
                "일부 기록을 지우지 못했습니다. 다른 창에서 검사 중이면 "
                "모두 닫고 다시 시도하세요.\n\n" + ", ".join(failed),
                parent=self.root)
            return
        self._log("검사 기록을 지웠습니다.")
        self.status_var.set("검사 기록을 지웠습니다")

    def _turn(self, step):
        if not self._busy and 0 <= self._page + step < getattr(self, "_pages", 0):
            self._page += step
            self._show_plan()

    def _tick_metrics(self, start):
        if self._busy and self._task_start == start:
            self._metrics_live.set(monitoring.sample())
            self.root.after(1000, self._tick_metrics, start)

    def set_exclusions(self, paths):
        self.exclusions = list(paths)
        self._buttons["exclude_dirs"].configure(text=f"제외 폴더 ({len(paths)})")

    def _resume(self, job=None):
        job = job or state.pending()
        if not job:
            messagebox.showinfo("이어하기", "중단된 검사가 없습니다.", parent=self.root)
            return
        try:
            job = features.recover(job)
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showwarning("이어하기", f"기존 폴더를 확인하세요. {exc}", parent=self.root)
            return
        # 이어하는 검사의 정밀 검사 여부는 그 검사에만 쓴다. 체크박스(=저장되는
        # 사용자 설정)는 건드리지 않아, 예전 기록을 이어한 뒤에도 다음 검사들이
        # 계속 캐시를 무시하는 일이 없게 한다.
        self._resume_precise = job["precise"]
        if job["precise"] and not self.precise.get():
            self._log("[참고] 이어하는 검사는 정밀 검사로 진행합니다(이번 검사에만 적용).")
        self.set_exclusions(job.get("excluded_dirs", []))
        self._resume_id = job.get("id")
        self._set_folder(job["roots"][0])
        self.compare_dirs = job["roots"][1:]
        self._combined.set(job["combined"])
        self._protect.set(job["protect"])
        self.excluded_exts_var.set(job["excluded"])
        self._render_compare_list()
        self.on_find()

    def on_find(self) -> None:
        # 이어하기로 시작했으면 같은 ID를 써서 그 기록을 이어 쓰고 끝나면 지운다.
        resume_id, self._resume_id = self._resume_id, None
        resume_precise, self._resume_precise = self._resume_precise, None
        root_dir = self._require_dir()
        if root_dir is None:
            return
        # 1순위(검사할 폴더) + 비교 폴더들. 비교 폴더가 없으면 단일 검사.
        roots = [root_dir] + list(self.compare_dirs)
        compare = len(roots) >= 2
        combined = compare and self._combined.get()
        if not all(self._allowed_root(r) for r in roots):
            return
        if compare:
            try:
                core.validate_compare_roots(*roots)
            except ValueError as exc:
                messagebox.showwarning("알림", str(exc), parent=self.root)
                return
        if self.plan and any(not it.keep for it in self.plan):
            if not messagebox.askyesno(
                    "새 검사",
                    "현재 검토 중인 삭제 계획이 사라집니다.\n"
                    "새로 검사할까요?",
                    parent=self.root):
                return

        # tk 변수는 반드시 메인 스레드에서 읽어 값만 워커로 넘긴다.
        excluded = core.parse_excluded_exts(self.excluded_exts_var.get())
        if any(core.excluded_path(root, self.exclusions) for root in roots):
            messagebox.showwarning("제외 폴더", "검사 대상이 제외 폴더에 포함되어 있습니다.",parent=self.root)
            return
        self.save_preferences()
        precise = self.precise.get() if resume_precise is None else resume_precise
        job = dict(precise=precise, excluded_dirs=list(self.exclusions), roots=roots, combined=combined, protect=self._protect.get(),
                   excluded=self.excluded_exts_var.get(),
                   id=resume_id or os.urandom(12).hex())
        try:
            guard = state.Protection(root_dir) if job["protect"] else None
        except OSError as exc:
            messagebox.showwarning("원본 보호", str(exc), parent=self.root)
            return
        if guard is not None and all(guard.contains(r) for r in roots):
            messagebox.showwarning(
                "원본 보호",
                "원본 보호는 1순위 폴더가 있는 드라이브 전체를 지키므로, "
                "지금 선택한 폴더에서는 지울 수 있는 파일이 없습니다.\n\n"
                "다른 드라이브의 폴더를 '비교할 폴더'로 추가하거나 "
                "원본 보호를 끄고 다시 검사하세요.",
                parent=self.root)
            return
        self._guard = guard
        self._locked.clear()

        self._picked.clear()
        self.plan = []
        self._clear_tree()
        self.delete_only_var.set(False)
        self._keep_rule_var.set(KEEP_RULE_NEWEST)
        self.keep_rule_combo.configure(values=self._keep_rule_base_values)
        self._update_summary()
        self._results_title_var.set("중복 검사 중")
        self._results_subtitle_var.set(
            "파일 크기 → 부분 해시 → 전체 SHA-256 순으로 비교합니다.")
        if len(roots) == 2:
            self._set_results_folder(f"비교  ·  {roots[0]}  ↔  {roots[1]}")
        elif compare:
            self._set_results_folder(
                f"비교  ·  {len(roots)}개 폴더  ·  1순위 {root_dir}")
        else:
            self._set_results_folder(f"폴더  ·  {root_dir}")
        self._show_results(step=2)
        self._show_loading("파일 크기와 해시를 비교하는 중...")
        self._set_metrics_loading()
        self.status_var.set("1단계 · 파일 스캔 준비 중...")
        self._set_status_dot(COLOR_PRIMARY)
        if compare:
            for rank, path in enumerate(roots, 1):
                self._log(f"{rank}순위 폴더: {path}")
            self._log("폴더 내부와 폴더 간 중복을 함께 검사합니다." if combined else
                      f"{len(roots)}개 폴더 중 2곳 이상에 겹치는 파일만 찾고, "
                      "순위가 높은 폴더의 파일을 남깁니다.")
        else:
            self._log(f"대상 폴더: {root_dir}")
        if any(core.is_drive_root(r) for r in roots):
            self._log("[참고] 드라이브 전체를 검사합니다. Windows·프로그램 폴더와 "
                      ".git·node_modules 같은 폴더는 자동으로 건너뜁니다.")
        if any(core.in_onedrive(r) for r in roots):
            self._log("[참고] OneDrive 폴더가 포함되어 있습니다. '온라인 전용' "
                      "파일은 내려받지 않도록 건너뛰고, 여기서 지운 파일은 "
                      "클라우드와 다른 기기에서도 지워집니다.")
        if excluded:
            self._log("제외 확장자: " + ", ".join(sorted(excluded)))
        else:
            self._log("제외 확장자 없음 (모든 파일 검사)")

        def worker(q, cancel):
            report = lambda p: q.put(("progress", p))  # noqa: E731
            try:
                job["identities"] = state.root_ids(roots)
                state.checkpoint(job)
            except (OSError, ValueError) as exc:
                # 이어하기 정보만 못 남길 뿐 검사는 할 수 있다.
                q.put(("log", "[참고] 이어하기 정보를 저장하지 못했습니다. "
                              f"검사는 계속합니다: {exc}"))
            cache = state.Cache(roots)
            try:
                cache.precise = job["precise"]
                monitoring.reset(roots, cache.devices)
                options = dict(excluded_dirs=job["excluded_dirs"], excluded_exts=excluded, cancel=cancel, report=report, cache=cache)
                result = (core.compare_folders(*roots, combined=combined, **options)
                          if compare else core.find_duplicates(root_dir, **options))
                result.stats = (cache.hits, cache.writes,
                                len(set(cache.devices)), cache.error)
                result.locked = self._guard.apply(result.plan) if self._guard else set()
            finally:
                cache.close()
            if not result.cancelled:
                state.finish(job["id"])
            return result

        self._start_task("중복 찾기", worker,
                         on_message=self._on_task_message,
                         on_done=self._after_find)

    def _after_find(self, result: core.FindResult) -> None:
        if result.cancelled:
            self._log("중복 찾기가 취소되었습니다 - 결과를 표시하지 않습니다.")
            self.plan = []
            self._clear_tree()
            self._hide_loading()
            self._update_summary()
            self._results_title_var.set("검사 결과")
            self._results_subtitle_var.set(
                "SHA-256이 일치하는 확정 중복만 표시합니다.")
            self._show_start()
            self.status_var.set("검사 중단 · 중단 검사 이어하기로 완료된 해시를 재사용합니다.")
            self._set_status_dot(COLOR_AMBER)
            return

        scan = result.scan
        self._log(
            f"1단계 완료: 파일 {len(scan.entries):,}개 "
            f"(0바이트 제외 {scan.skipped_empty:,}개, "
            f"하드링크 제외 {scan.skipped_hardlinks:,}개, "
            f"확장자 제외 {scan.excluded:,}개, 오류 {len(scan.errors):,}건)")
        if scan.skipped_protected:
            self._log(f"[참고] 시스템·프로그램·개발 폴더와 시스템 파일 "
                      f"{scan.skipped_protected:,}곳은 검사하지 않았습니다.")
        if scan.skipped_cloud:
            self._log(f"[참고] 클라우드에만 있는 파일 {scan.skipped_cloud:,}개는 "
                      "내려받지 않도록 건너뛰었습니다.")
        self._log(
            f"2단계 완료: 크기 그룹 {result.group_count:,}개 / "
            f"후보 {result.candidates:,}개")
        self._log(core.summarize_find(result))
        self._log(
            f"결과: 그룹 {len(result.clusters):,}개, "
            f"파일 {len(result.plan):,}개 "
            f"(삭제 대상 {len(result.delete_targets):,}개)")
        if result.primary_extra:
            self._log(
                f"[참고] 유지 쪽(순위가 가장 높은) 폴더 안에서만 겹치는 사본 "
                f"{result.primary_extra:,}개는 이번 비교에서 제외했습니다.")
        self._log_errors(result.errors)

        self.plan = result.plan
        self._locked = result.locked
        hits, writes, disks, cache_error = result.stats
        self._log(f"저장장치 작업 그룹 {disks}개 · 해시 재사용 {hits:,}회 · 신규 {writes:,}회")
        if cache_error:
            self._log(f"[참고] 검사 기록을 쓸 수 없어 기록 없이 검사했습니다: {cache_error}")
        self._compare_roots = result.roots
        self._plan_from_csv = False
        self._results_title_var.set("검사 결과")
        if self._compare_roots:
            self._results_subtitle_var.set(
                "통합 검사 · 1순위 내부 사본도 포함됩니다. 그룹당 1개만 유지합니다."
                if result.combined else "여러 폴더에 걸쳐 SHA-256이 일치하는 파일만 표시합니다.")
            if result.combined:
                cross = sum(len({e.side for e in c.entries}) > 1 for c in result.clusters)
                self._log(f"내부 전용 {len(result.clusters)-cross}그룹 · 폴더 간 {cross}그룹 (혼합 포함)")
            self._keep_rule_var.set(KEEP_RULE_FIRST)
            self.keep_rule_combo.configure(values=KEEP_RULE_COMPARE)
        else:
            self._results_subtitle_var.set(
                "SHA-256이 일치하는 확정 중복만 표시합니다.")
            self._keep_rule_var.set(KEEP_RULE_NEWEST)
            self.keep_rule_combo.configure(values=self._keep_rule_base_values)
        if self._guard:
            self._results_subtitle_var.set(f"원본 보호 중 · {self._guard.root} 드라이브 전체 유지")
        self._hide_loading()
        self._set_step(3)
        self._show_plan(announce=True)
        self._update_summary()
        if not self.plan:
            self.status_var.set("중복 파일 없음")
            self._show_empty("no_results")
            self._set_status_dot(COLOR_DISABLED)
        else:
            self.status_var.set(
                f"완료 · 그룹 {len(result.clusters):,}개 / 파일 "
                f"{len(result.plan):,}개 · 총 {result.timings['total']:.2f}초")
            self._set_status_dot(COLOR_GREEN)

    def _log_errors(self, errors) -> None:
        if not errors:
            return
        self._log(f"[참고] 접근 불가/오류로 건너뛴 항목 {len(errors):,}건")
        for path, msg in errors[:FAILURE_LOG_PREVIEW]:
            self._log(f"  [건너뜀] {path or '(경로 없음)'} - {msg}")
        if len(errors) > FAILURE_LOG_PREVIEW:
            self._log(f"  … 외 {len(errors) - FAILURE_LOG_PREVIEW:,}건")

    # ------------------------------------------------------------------
    # 트리 표시 (300행씩 나눠서 넣어 UI 멈춤 방지)
    # ------------------------------------------------------------------
    def _on_tree_xscroll(self, first: str, last: str) -> None:
        """가로 스크롤이 필요할 때만 스크롤바를 보여 준다."""
        try:
            self._tree_hbar.set(first, last)
            # 1~2px 수준의 미세한 넘침까지 스크롤바로 만들면
            # 스크롤바 폭 때문에 다시 넘치는 피드백이 생긴다.
            overflow = float(first) > 0.001 or float(last) < 0.98
            if overflow:
                if not self._tree_hbar.grid_info():
                    self._tree_hbar.grid()
            elif self._tree_hbar.grid_info():
                self._tree_hbar.grid_remove()
        except (tk.TclError, TypeError, ValueError):
            pass

    def _clear_tree(self) -> None:
        self._tree_gen += 1
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._rows = None
        self._page_text.set("")
        self._tree_ops = []
        self._tree_pos = 0
        self._tree_inserted = 0
        self._tree_truncated = False
        self._tree_total_items = 0
        self._row_items.clear()
        self._item_rows.clear()
        self._group_nodes.clear()
        self._group_items.clear()
        self._all_groups = {}
        self._pages = 0

    def _show_plan(self, announce: bool = False) -> None:
        self._clear_tree()
        gen = self._tree_gen
        self._tree_announce = announce
        if announce or not hasattr(self, "_filters"):
            self._reset_review()
        scope, query, minimum, by_size = self._filters

        by_cluster: dict[int, list[core.PlanItem]] = {}
        for it in self.plan:
            by_cluster.setdefault(it.cluster_id, []).append(it)

        only_delete = bool(self.delete_only_var.get())
        selected: list[tuple[int, list[core.PlanItem]]] = []
        for cid in sorted(by_cluster):
            items = by_cluster[cid]
            if only_delete and not any(not it.keep for it in items):
                continue
            if items[0].size < minimum or (query and not any(query in it.path.casefold() for it in items)):
                continue
            if scope == "보호 포함":
                if cid not in self._locked:
                    continue
            elif scope != "전체 유형":
                sides = {it.side for it in items}
                if -1 in sides and self._plan_from_csv:
                    continue
                kind = "내부만" if len(sides)==1 else ("혼합" if len(items)>len(sides) else "폴더 간만")
                if kind != scope:
                    continue
            selected.append((cid, items))
        if by_size:
            selected.sort(key=lambda pair: -sum(it.size for it in pair[1] if not it.keep))
        self._matching = {cid for cid, _ in selected}
        self._picked.intersection_update(self._matching)

        self._all_groups = by_cluster
        total = sum(len(items) for _, items in selected)
        self._pages = (total + TREE_DISPLAY_LIMIT - 1) // TREE_DISPLAY_LIMIT
        self._page = 0 if announce else max(0, min(self._page, self._pages - 1))
        start = self._page * TREE_DISPLAY_LIMIT
        stop = min(total, start + TREE_DISPLAY_LIMIT)
        self._page_text.set(f"{self._page+1} / {self._pages} 페이지 · {start+1:,}–{stop:,} / {total:,}개" if total else "결과 없음")
        if self._pages > 1:
            self._page_nav.pack(side="right")
        else:
            self._page_nav.pack_forget()
        ops = []
        pos = 0
        for cid, items in selected:
            end = pos + len(items)
            if end > start and pos < stop:
                ops.append((cid, items[max(0,start-pos):stop-pos]))
            pos = end
            if pos >= stop:
                break
        truncated = self._pages > 1
        self._tree_ops = ops
        self._tree_pos = 0
        self._tree_inserted = 0
        self._tree_truncated = truncated
        self._tree_total_items = sum(len(items) for _cid, items in selected)
        self._update_summary()
        self._refresh_action_buttons()

        if not ops:
            if self.plan:
                self._show_empty("filtered")
            elif not self.plan:
                self._show_empty("no_results")
            else:
                self._hide_empty()
            return

        self._hide_empty()
        self.root.after(1, lambda: self._insert_tree_chunk(gen))

    def _insert_tree_chunk(self, gen: int) -> None:
        if gen != self._tree_gen:
            return
        if self._tree_pos == 0:
            self._rows = self._render_rows()
            self._tree_pos = 1
        for _ in range(TREE_INSERT_CHUNK):
            try:
                next(self._rows)
            except StopIteration:
                break
        else:
            self.root.after(16, lambda: self._insert_tree_chunk(gen))
            return

        if self._tree_truncated and self._tree_announce:
            self._log(
                f"[참고] 결과가 많아({self._tree_total_items:,}개) 화면에는 "
                f"한 페이지에 최대 {TREE_DISPLAY_LIMIT:,}개를 표시합니다. CSV는 전체, 삭제는 선택 그룹 기준입니다.")
        self._tree_announce = False

    # ------------------------------------------------------------------
    # 수동 유지 선택 / 필터 / 정렬 보조
    # ------------------------------------------------------------------
    def _on_tree_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if self._busy:
            return
        item = self._row_items.get(iid)
        if item is None:
            if "indicator" in self.tree.identify_element(event.x, event.y):
                return
            for cid, node in self._group_nodes.items():
                if node == iid and any(not i.keep for i in self._group_items[cid]):
                    self._picked.symmetric_difference_update({cid})
                    self._update_group_visual(cid)
                    self._update_summary()
                    return "break"
            return
        if self.tree.identify_column(event.x) != "#5":
            return
        self._toggle_item(iid, item)

    def _on_tree_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        item = self._row_items.get(iid)
        if item is None:
            return
        if self.tree.identify_column(event.x) == "#5":
            return
        self._toggle_item(iid, item)

    def _toggle_item(self, iid: str, item: core.PlanItem) -> None:
        now = time.perf_counter()
        if iid == self._last_toggle_iid and now - self._last_toggle_at < 0.35:
            return
        self._last_toggle_iid = iid
        self._last_toggle_at = now
        self._make_keeper(item)

    def _render_rows(self):
        for cid, visible in self._tree_ops:
            items = self._all_groups[cid]
            head = items[0]
            keep_count = sum(1 for it in items if it.keep)
            node = self.tree.insert(
                "", "end", open=True, tags=("group",),
                text=(self._mark(cid) + self._scope_label(items) + f"그룹 {cid} · {len(items)}개 파일 · "
                      f"{core.human_size(head.size)} · "
                      f"유지 {keep_count} / 삭제 {len(items) - keep_count}"))
            self._group_nodes[cid] = node
            self._group_items[cid] = items
            yield
            for it in visible:
                iid = self.tree.insert(node, "end", text=os.path.basename(it.path),
                                       values=(
                    self._display_folder(it),
                    _kind_label(it.kind),
                    core.human_size(it.size),
                    _fmt_time(it.mtime),
                    "● 유지" if it.keep else "○ 삭제",
                ), tags=("keep",) if it.keep else ("delete",))
                self._row_items[iid] = it
                self._item_rows[it.path] = iid
                self._tree_inserted += 1
                yield

    def _make_keeper(self, item: core.PlanItem) -> None:
        if self._busy:
            # 삭제/검증/CSV 저장 중에는 유지 파일을 바꾸지 않는다.
            self.status_var.set("작업 중에는 유지 파일을 바꿀 수 없습니다.")
            return
        if item.cluster_id in self._locked:
            self.status_var.set("원본 보호 그룹은 유지 파일을 변경할 수 없습니다.")
            return
        if item.keep:
            self.status_var.set(
                "이미 유지 중인 파일입니다. 다른 사본을 선택하면 교체됩니다.")
            return
        items = self._group_items.get(item.cluster_id)
        if not items:
            return
        for other in items:
            other.keep = (other is item)
        self._keep_rule_var.set(KEEP_RULE_MANUAL)
        self._update_group_visual(item.cluster_id)
        self._update_summary()
        self.status_var.set(
            f"유지 파일 변경 · 그룹 {item.cluster_id} · "
            f"{os.path.basename(item.path)}")
        self._log(
            f"[선택] 그룹 {item.cluster_id}: 유지 파일을 "
            f"'{item.path}'로 변경")
        self._set_status_dot(COLOR_PRIMARY)

    def _display_folder(self, it: core.PlanItem) -> str:
        """표의 '위치' 칸. 여러 폴더 비교면 'N순위 · 폴더이름/하위'로 줄여 보인다."""
        folder = os.path.dirname(it.path)
        roots = self._compare_roots
        if not roots or not 0 <= it.side < len(roots):
            return folder
        root = roots[it.side]
        name = os.path.basename(root.rstrip("\\/")) or root   # D:\ -> "D:\"
        try:
            rel = os.path.relpath(folder, root)
        except ValueError:
            return folder
        where = name if rel == "." else os.path.join(name, rel)
        return f"{it.side + 1}순위  ·  {where}"

    def _scope_label(self, items):
        if not self._compare_roots:
            return ""
        sides = {it.side for it in items}
        if len(sides) == 1:
            return f"[{items[0].side + 1}순위 내부] "
        return "[내부+폴더 간] " if len(items) > len(sides) else "[폴더 간] "

    def _update_group_visual(self, cid: int) -> None:
        items = self._group_items.get(cid, [])
        node = self._group_nodes.get(cid)
        if node is None:
            return
        keep_count = sum(1 for it in items if it.keep)
        head = items[0]
        self.tree.item(
            node,
            text=(self._mark(cid) + self._scope_label(items) + f"그룹 {cid} · {len(items)}개 파일 · "
                  f"{core.human_size(head.size)} · "
                  f"유지 {keep_count} / 삭제 {len(items) - keep_count}"))
        for it in items:
            iid = self._item_rows.get(it.path)
            if iid is None:
                continue
            self.tree.set(iid, "plan", "● 유지" if it.keep else "○ 삭제")
            self.tree.item(
                iid, tags=("keep",) if it.keep else ("delete",))

    def _on_tree_space(self, _event=None) -> None:
        iid = self.tree.focus()
        item = self._row_items.get(iid)
        if item is not None:
            self._make_keeper(item)

    def _on_tree_context(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        item = self._row_items.get(iid)
        if item is None:
            return
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self._context_item = item
        try:
            self._context_menu.entryconfigure(
                0, state="disabled" if item.keep else "normal")
            self._context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._context_menu.grab_release()

    def _context_make_keeper(self) -> None:
        if self._context_item is not None:
            self._make_keeper(self._context_item)

    def _context_open_folder(self) -> None:
        if self._context_item is None:
            return
        folder = os.path.dirname(self._context_item.path)
        try:
            os.startfile(folder)          # type: ignore[attr-defined]
        except Exception as exc:          # noqa: BLE001
            self.status_var.set(f"폴더를 열 수 없습니다: {exc}")

    def _context_copy_path(self) -> None:
        if self._context_item is None:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._context_item.path)
            self.status_var.set("파일 경로를 클립보드에 복사했습니다.")
        except tk.TclError:
            pass

    def _expand_all(self) -> None:
        for node in self._group_nodes.values():
            self.tree.item(node, open=True)

    def _collapse_all(self) -> None:
        for node in self._group_nodes.values():
            self.tree.item(node, open=False)

    def _on_filter_change(self) -> None:
        if self._busy:
            return
        try:
            minimum = int(self._minimum.get().strip() or "0")
            if minimum < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("최소 크기", "0 이상의 정수를 입력하세요.", parent=self.root)
            return
        self._minimum.set(str(minimum))
        self._filters = (self._scope.get(), self._query.get().strip().casefold(),
                         minimum * 1048576, self._sort.get())
        self._picked.clear()
        self._page = 0
        self._show_plan()

    def _on_keep_rule_change(self, _event=None) -> None:
        label = self._keep_rule_var.get()
        if label in (KEEP_RULE_MANUAL, KEEP_RULE_CSV) or not self.plan:
            return
        groups: dict[int, list[core.PlanItem]] = {}
        for it in self.plan:
            groups.setdefault(it.cluster_id, []).append(it)
        by_rank = label in (KEEP_RULE_FIRST, KEEP_RULE_SECOND)
        for items in groups.values():
            if items[0].cluster_id in self._locked:
                continue
            if by_rank:
                # 그룹 안에서 순위가 가장 높은(또는 낮은) 폴더의 파일 중 최신 1개.
                sides = [x.side for x in items]
                want = min(sides) if label == KEEP_RULE_FIRST else max(sides)
                pool = [x for x in items if x.side == want]
                keeper = max(pool, key=lambda x: (x.mtime, x.path))
            elif label == KEEP_RULE_OLDEST:
                keeper = min(items, key=lambda x: (x.mtime, x.path))
            elif label == KEEP_RULE_SHORTEST:
                keeper = min(items, key=lambda x: (len(x.path), x.path))
            else:
                keeper = max(items, key=lambda x: (x.mtime, x.path))
            for it in items:
                it.keep = (it is keeper)
        self._show_plan()
        self._update_summary()
        self.status_var.set(f"유지 기준 적용 · {label}")
        self._log(f"유지 기준 적용: {label}")
        self._set_status_dot(COLOR_PRIMARY)

    # ------------------------------------------------------------------
    # 삭제 (확인 -> 검증+삭제를 한 작업으로 실행)
    # ------------------------------------------------------------------
    def on_delete(self, quarantine=False) -> None:
        scope, query, minimum, by_size = self._filters
        if (self._scope.get() != scope or self._query.get().strip().casefold() != query
                or (self._minimum.get().strip() or "0") != str(minimum // 1048576)
                or self._sort.get() != by_size):
            messagebox.showwarning("필터 적용", "변경한 조건을 적용한 후 그룹을 다시 선택하세요.", parent=self.root)
            return
        chosen = self._chosen()
        targets = [it for it in chosen if not it.keep]
        if not targets:
            messagebox.showinfo(
                "알림", "처리할 파일이 없습니다.", parent=self.root)
            return
        deep = True
        method = "quarantine" if quarantine else ("trash" if self.use_trash_var.get() else "permanent")
        action = core.action_word(method)
        # 작업 중 화면 조작과 분리하기 위해 항목까지 복사해서 넘긴다.
        try:
            snapshot = [dataclasses.replace(it) for it in state.deletion_plan(chosen, self._guard)]
        except ValueError as exc:
            messagebox.showwarning("원본 보호", str(exc), parent=self.root)
            return
        total_size = sum(it.size for it in targets)
        groups = len({it.cluster_id for it in targets})

        hidden_note = ("선택한 그룹 전체에 적용합니다. 다른 페이지의 사본도 포함됩니다.\n"
                       if self._tree_truncated else "")
        by_drive = {}
        for it in targets:
            key = os.path.splitdrive(it.path)[0] or "로컬"
            count, size = by_drive.get(key, (0, 0))
            by_drive[key] = count+1, size+it.size
        hidden_note += "".join(f"{drive}  {count:,}개 · {core.human_size(size)}\n"
                               for drive, (count,size) in sorted(by_drive.items())) + "\n"
        onedrive_note = ""
        if any(core.in_onedrive(it.path) for it in targets):
            onedrive_note = (
                "※ OneDrive 폴더 안의 파일이 있습니다. 지우면 클라우드와 다른 "
                "기기에서도 지워집니다.\n\n")
        if quarantine:
            title = "선택 사본 격리"
            how = ("각 파일의 원래 폴더 아래 .dupfinder-quarantine으로 이동하고 경로를 기록합니다. "
                   "디스크 공간은 늘어나지 않습니다. 계속할까요?")
        elif method == "trash":
            how = ("지운 파일은 휴지통으로 갑니다. 휴지통이 없는 드라이브의 "
                   "파일은 건너뜁니다.\n\n계속하시겠습니까?")
            title = "삭제 확인 (휴지통)"
        else:
            how = "휴지통을 거치지 않는 완전 삭제입니다. 계속하시겠습니까?"
            title = "삭제 확인 (완전 삭제)"
        msg = (
            f"처리 대상: {len(targets):,}개 파일 "
            f"(총 {core.human_size(total_size)}), "
            f"{groups:,}개 그룹\n\n"
            f"{hidden_note}{onedrive_note}"
            "확인 후 '유지 파일'과 각 대상의 내용을 다시 검증한 뒤 처리합니다.\n"
            "유지 파일이 사라졌거나 내용이 바뀐 그룹은 자동으로 보류됩니다.\n\n"
            f"{how}"
        )
        if not messagebox.askyesno(
                title, msg, icon="warning", parent=self.root):
            self._log(f"사용자가 {action}를 취소했습니다.")
            return

        self._log(
            f"처리 시작: 대상 {len(targets):,}개 / {groups:,}개 그룹 "
            f"({core._METHOD_LABELS[method]}, "
            f"내용 해시 재검증 {'사용' if deep else '미사용'})")
        # 영구 삭제를 묻는 Windows 확인 창의 소유 창(앱 창 뒤에 숨지 않게)
        try:
            owner_hwnd = int(self.root.wm_frame(), 16)
        except (tk.TclError, ValueError):
            owner_hwnd = None

        def worker(q, cancel):
            # 기록 파일을 만들 수 없으면 아무것도 지우지 않고 오류로 끝난다.
            with core.DeletionJournal() as journal:
                run = core.verify_and_delete(
                    snapshot, protection=self._guard, deep=deep, cancel=cancel, method=method,
                    journal=journal, owner_hwnd=owner_hwnd,
                    report=lambda p: q.put(("progress", p)))
            run.journal_path = journal.path
            return run

        self._delete_action = action
        self._start_task("사본 격리" if quarantine else "중복 파일 삭제", worker,
                         on_message=self._on_task_message,
                         on_done=self._after_delete_run)

    def _after_delete_run(self, run: core.DeleteRun) -> None:
        vr, dr = run.verify, run.delete
        action = core.action_word(dr.method)

        self._log(
            f"검증 결과: {action} 가능 {len(vr.ok):,}개, 그룹 보류 {len(vr.blocked):,}개"
            f"(대상 {vr.blocked_targets:,}개), 누락 {len(vr.missing):,}개, "
            f"변경 {len(vr.changed):,}개, 하드링크 {len(vr.links):,}개, "
            f"읽기 오류 {len(vr.errors):,}개")
        if vr.protected:
            self._log(f"  [보호] 시스템·프로그램·개발 폴더 안의 대상 "
                      f"{len(vr.protected):,}개는 지우지 않습니다.")
        if vr.cloud:
            self._log(f"  [클라우드] 클라우드에만 있는 대상 {len(vr.cloud):,}개는 "
                      "건너뜁니다.")
        if vr.busy:
            self._log(f"  [사용 중] 다른 프로그램이 쓰고 있는 대상 {len(vr.busy):,}개는 "
                      "건너뜁니다. 그 프로그램을 닫고 다시 검사하세요.")
        for blocked in vr.blocked[:FAILURE_LOG_PREVIEW]:
            self._log(
                f"  [보류] 그룹 {blocked.cluster_id} - {blocked.reason} "
                f"(대상 {blocked.targets:,}개, 유지 파일: {blocked.keeper_path})")
        if len(vr.blocked) > FAILURE_LOG_PREVIEW:
            self._log(f"  … 외 그룹 "
                      f"{len(vr.blocked) - FAILURE_LOG_PREVIEW:,}개 보류")
        if vr.size_only:
            self._log(f"[주의] 해시 재검증 없이 크기만 확인한 항목: "
                      f"{vr.size_only:,}개")

        if vr.cancelled:
            dr.cancelled = True
        if vr.cancelled and not dr.attempted and not dr.journal_error:
            self._log(f"검증이 취소되었습니다 - 아무것도 {action}하지 않았습니다.")
            self.status_var.set("검증 취소됨")
            return

        if not vr.ok and not dr.cancelled and not dr.journal_error:
            self._log(f"검증을 통과한 {action} 대상이 없습니다.")
            self.status_var.set(f"{action} 보류 (검증 실패)")
            messagebox.showwarning(
                f"{action} 보류",
                f"검증을 통과한 파일이 없어 아무것도 {action}하지 않았습니다.\n"
                f"유지 파일 문제로 보류된 그룹: {len(vr.blocked):,}개\n"
                f"대상 누락 {len(vr.missing):,} / 변경 {len(vr.changed):,} / "
                f"하드링크 {len(vr.links):,} / 오류 {len(vr.errors):,} / "
                f"보호 폴더 {len(vr.protected):,} / 클라우드 {len(vr.cloud):,} / "
                f"사용 중 {len(vr.busy):,}",
                parent=self.root)
            return

        if dr.cancelled and not dr.attempted and not dr.journal_error:
            self._log(f"중지 요청으로 {action}를 시작하지 않았습니다.")
            self.status_var.set(f"{action} 취소됨")
            return

        removed = set(dr.removed)
        self._picked.clear()
        freed = sum(it.size for it in self.plan if it.path in removed)
        self.plan = [it for it in self.plan if it.path not in removed]
        # 유지 파일만 남은 그룹(1개짜리)은 더 이상 중복이 아니므로 뺀다.
        group_sizes: dict[int, int] = {}
        for it in self.plan:
            group_sizes[it.cluster_id] = group_sizes.get(it.cluster_id, 0) + 1
        self.plan = [it for it in self.plan if group_sizes[it.cluster_id] >= 2]
        if not any(not it.keep for it in self.plan):
            self.plan = []
            self._clear_tree()
            self._update_summary()
            self._results_title_var.set("정리 완료")
            self._results_subtitle_var.set(
                f"{action}한 파일과 남은 유지 파일을 정리했습니다.")
            if dr.method == "quarantine":
                done_text = f"{dr.deleted}개 격리 · 이동 경로는 상세 로그의 기록 파일 참조"
            elif dr.method == "trash":
                done_text = (f"{dr.deleted:,}개 파일을 휴지통으로 보냈습니다 · "
                             "휴지통을 비우면 "
                             f"{core.human_size(freed)}가 확보됩니다")
            else:
                done_text = (f"{dr.deleted:,}개 파일을 삭제했습니다 · "
                             f"{core.human_size(freed)} 확보")
            self._show_empty("done", done_text)
        else:
            self._show_plan()

        self._log(
            f"{action} {'중지' if dr.cancelled or dr.journal_error else '완료'}: 성공 {dr.deleted:,}개, 보류 {dr.skipped:,}개, "
            f"실패 {dr.failed:,}개 (시도 {dr.attempted:,}개) "
            f"· 소요 {_fmt_seconds(dr.elapsed)}")
        if dr.cancelled:
            self._log("중지 요청으로 처리를 멈췄습니다.")
        if dr.skips:
            self._log_failures(dr.skips, dr.skipped, "건너뜀")
        if dr.failures:
            self._log_failures(dr.failures, dr.failed, f"{action} 실패")
        if run.journal_path:
            self._log(f"{action} 기록: {run.journal_path}")
        if dr.journal_error:
            self._log(f"[중단] {action} 기록을 남길 수 없어 남은 파일은 처리하지 "
                      f"않았습니다: {dr.journal_error}")
            messagebox.showwarning(
                f"{action} 중단",
                f"{action} 기록 파일에 쓸 수 없어 중간에 멈췄습니다.\n"
                "디스크 공간이나 백신 프로그램을 확인한 뒤 다시 시도하세요.\n\n"
                f"{dr.journal_error}", parent=self.root)

        self.status_var.set(
            f"{action} {'중지됨' if dr.cancelled or dr.journal_error else '완료'}: "
            f"성공 {dr.deleted:,}개, 보류 {dr.skipped:,}개, "
            f"실패 {dr.failed:,}개 · 처리 용량 {core.human_size(freed)}")
        self._refresh_action_buttons()

        if dr.failed or dr.skipped or vr.blocked:
            messagebox.showwarning(
                f"{action} 결과 (일부 보류/실패)",
                f"성공 {dr.deleted:,}개 / 보류 {dr.skipped:,}개 / "
                f"실패 {dr.failed:,}개\n"
                f"유지 파일 문제로 보류된 그룹: {len(vr.blocked):,}개\n"
                "자세한 사유는 로그와 삭제 기록 파일에서 확인하세요."
                + (f"\n\n{run.journal_path}" if run.journal_path else ""),
                parent=self.root)

    # ------------------------------------------------------------------
    # CSV 저장 / 불러오기
    # ------------------------------------------------------------------
    def on_export_csv(self) -> None:
        if not self.plan:
            messagebox.showinfo(
                "알림", "내보낼 목록이 없습니다.", parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="중복 목록 CSV 저장",
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile="dup_list.csv")
        if not path:
            return
        items = [dataclasses.replace(it) for it in self.plan]

        def worker(q, cancel):
            return core.export_plan_csv(path, items)

        def done(count: int) -> None:
            self._log(f"CSV 저장 완료: {path} ({count:,}개 항목)")
            self.status_var.set(f"CSV 저장 완료 · {count:,}개 항목")
            messagebox.showinfo(
                "완료", f"{count:,}개 항목을 저장했습니다.\n{path}",
                parent=self.root)

        self._start_task("CSV 내보내기", worker,
                         on_message=self._on_task_message, on_done=done)

    def on_load_csv(self) -> None:
        if self._protect.get() and not os.path.isdir(self.selected_dir.get()):
            messagebox.showwarning("원본 보호", "보호할 원본 폴더를 먼저 선택하세요.", parent=self.root)
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="중복 목록 CSV 불러오기",
            filetypes=[("CSV", "*.csv")])
        if not path:
            return

        self._picked.clear()
        self.plan = []
        self._clear_tree()
        self.delete_only_var.set(False)
        self._set_metrics_loading()
        self._results_title_var.set("목록 불러오는 중")
        self._results_subtitle_var.set("CSV에 저장된 삭제 계획을 불러옵니다.")
        self._set_results_folder(f"CSV  ·  {os.path.basename(path)}")
        self._show_results(step=3)
        self._show_loading("CSV 목록을 불러오는 중...")
        self.status_var.set("CSV 목록을 불러오는 중...")
        self._set_status_dot(COLOR_PRIMARY)

        def worker(q, cancel):
            return core.import_plan_csv(path)

        def done(res: core.CsvImportResult) -> None:
            self.plan = res.items
            self._guard = state.Protection(self.selected_dir.get()) if self._protect.get() else None
            self._locked = self._guard.apply(self.plan, preserve=True) if self._guard else set()
            self._compare_roots = ()
            self._plan_from_csv = True
            self._results_title_var.set("불러온 목록 · 원본 보호" if self._guard else "불러온 목록")
            self._results_subtitle_var.set(
                "CSV에 저장된 삭제 계획입니다. 삭제 전 다시 검증합니다.")
            values = tuple(self._keep_rule_base_values) + (KEEP_RULE_CSV,)
            self.keep_rule_combo.configure(values=values)
            self._keep_rule_var.set(KEEP_RULE_CSV)
            self._hide_loading()
            self._show_plan(announce=True)
            n_delete = sum(1 for it in self.plan if not it.keep)
            self._log(f"CSV 불러옴: {path}")
            self._log(f"총 {len(self.plan):,}개 항목 "
                      f"(삭제 예정 {n_delete:,}개, 유지 {len(self.plan) - n_delete:,}개)")
            if res.skipped_rows:
                self._log(f"[참고] 형식이 맞지 않아 건너뛴 줄: "
                          f"{res.skipped_rows:,}개")
            if res.duplicate_rows:
                self._log(f"[참고] 중복 경로로 건너뛴 줄: "
                          f"{res.duplicate_rows:,}개")
            if res.missing_sha256:
                self._log(f"[참고] 해시 정보가 없는 항목: "
                          f"{res.missing_sha256:,}개 "
                          f"(삭제 전 유지 파일과 내용을 직접 대조합니다)")
            self._log("삭제 시 유지 파일과 각 대상의 내용을 다시 검증하며, "
                      "유지 파일이 없거나 바뀐 그룹은 자동 보류됩니다.")
            self.status_var.set(
                f"CSV 로드 완료 · {len(self.plan):,}개 항목 "
                f"(삭제 예정 {n_delete:,}개)")
            self._update_summary()
            self._set_step(3)
            if not self.plan:
                self._show_empty(
                    "no_results", "CSV에서 유효한 중복 항목을 찾지 못했습니다.")
                self._set_status_dot(COLOR_DISABLED)
            else:
                self._set_status_dot(COLOR_GREEN)

        self._start_task("CSV 불러오기", worker,
                         on_message=self._on_task_message, on_done=done)

    # ------------------------------------------------------------------
    # 빈 폴더
    # ------------------------------------------------------------------
    def on_empty_dirs(self) -> None:
        if self._protect.get():
            messagebox.showinfo("원본 보호", "보호 중에는 빈 폴더를 삭제하지 않습니다.", parent=self.root)
            return
        root_dir = self._require_dir()
        if root_dir is None:
            return

        def worker(q, cancel):
            return core.find_empty_dirs(
                root_dir, excluded_dirs=self.exclusions, cancel=cancel,
                report=lambda p: q.put(("progress", p)))

        self._start_task("빈 폴더 검색", worker,
                         on_message=self._on_task_message,
                         on_done=self._after_empty_scan)

    def _after_empty_scan(self, dirs: list[str]) -> None:
        if not dirs:
            self._log("빈 폴더가 없습니다.")
            self.status_var.set("빈 폴더 없음")
            messagebox.showinfo(
                "알림", "삭제할 빈 폴더가 없습니다.", parent=self.root)
            return

        self._log(f"빈 폴더 {len(dirs):,}개 발견 (깊은 폴더부터 삭제):")
        for path in dirs[:EMPTY_DIR_LOG_PREVIEW]:
            self._log(f"  {path}")
        if len(dirs) > EMPTY_DIR_LOG_PREVIEW:
            self._log(f"  … 외 {len(dirs) - EMPTY_DIR_LOG_PREVIEW:,}개")

        msg = (
            f"빈 폴더 {len(dirs):,}개를 삭제하시겠습니까?\n\n"
            "가장 깊은 폴더부터 os.rmdir로 삭제하며, 그 사이 파일이 생기면 "
            "자동으로 실패 처리됩니다(강제 삭제 없음)."
        )
        if not messagebox.askyesno(
                "빈 폴더 삭제 확인", msg, icon="warning",
                parent=self.root):
            self.status_var.set(f"빈 폴더 {len(dirs):,}개 발견 (삭제 취소)")
            return

        snapshot = list(dirs)
        self.root.after(0, lambda: self._start_empty_delete(snapshot))

    def _start_empty_delete(self, dirs: list[str]) -> None:
        def worker(q, cancel):
            return core.delete_empty_dirs(
                dirs, cancel=cancel,
                report=lambda p: q.put(("progress", p)))

        self._start_task("빈 폴더 삭제", worker,
                         on_message=self._on_task_message,
                         on_done=self._after_empty_delete)

    def _after_empty_delete(self, res: core.DirDeleteResult) -> None:
        self._log(f"빈 폴더 삭제 완료: 성공 {res.deleted:,}개, "
                  f"실패 {res.failed:,}개 (시도 {res.attempted:,}개) "
                  f"· 소요 {_fmt_seconds(res.elapsed)}")
        if res.cancelled:
            self._log("중지 요청으로 처리를 멈췄습니다.")
        if res.failures:
            self._log_failures(res.failures, res.failed, "폴더 삭제")
        self.status_var.set(
            f"빈 폴더 삭제 완료: 성공 {res.deleted:,}개, 실패 {res.failed:,}개")


def _fmt_time(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, ValueError):
        return ""


def main() -> None:
    # 배포용 EXE 점검(GitHub Actions). 화면을 띄우지 않고 결과 코드로 끝낸다.
    if "--self-test" in sys.argv:
        import selftest
        sys.exit(selftest.run(selftest.report_arg(sys.argv)))

    # Windows 고해상도 화면에서 글자가 흐려지지 않게 (실패해도 무해)
    if sys.platform == "win32":
        try:
            from ctypes import windll
            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:                             # noqa: BLE001
            pass

    root = tk.Tk()
    DupFinderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
