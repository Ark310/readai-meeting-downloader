"""Read AI Meeting Downloader - browse your Read AI meetings, tick the ones you want, export them to one folder."""
import os
import queue
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import readai_core as core

CHECKED, UNCHECKED = "☑", "☐"
DEFAULT_OUT = os.path.join(os.path.expanduser("~"), "Documents", "Read AI Meeting Exports", "Meetings")
RULES_HELP = ("# One rule per line:   keyword = Client Name\n"
              "# The keyword is matched (case-insensitive) against the meeting title and attendee emails.\n"
              "# The first matching rule wins. Meetings without a match are sorted by attendee email domain.\n"
              "# Examples:\n"
              "# acme = Acme Corp\n"
              "# @globex.com = Globex\n")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Read AI Meeting Downloader")
        self.log_path = core.setup_logging()
        core.log.info("App started")
        self.settings = core.load_settings()
        self.geometry(self.settings.get("geometry", "1180x760"))
        self.minsize(900, 560)
        self.auth = core.Auth(core.SecureStore(os.path.join(core.APP_DIR, "credentials.bin")))
        self.api = core.ReadAI(self.auth)

        self.meetings = {}      # id -> meeting
        self.names = {}         # id -> export base name
        self.clients = {}       # id -> client
        self.status = {}        # id -> status text for this session
        self.exported = set()   # ids present in the output folder's index
        self.checked = set()
        self.sort = ("date", True)
        self.events = queue.Queue()
        self.cancel_evt = threading.Event()
        self.worker = None

        self._build()
        self._load_meetings(core.load_cache())
        self._update_account()
        self.after(100, self._pump)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        if not self.auth.connected:
            self.after(300, self._connect_dialog)

    # ------------------------------------------------------------ layout

    def _build(self):
        pad = {"padx": 6, "pady": 4}

        acct = ttk.Frame(self)
        acct.pack(fill="x", **pad)
        self.acct_var = tk.StringVar()
        ttk.Label(acct, textvariable=self.acct_var, font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(acct, text="Disconnect", command=self._disconnect).pack(side="right")
        ttk.Button(acct, text="Connect account…", command=self._connect_dialog).pack(side="right", padx=4)

        bar = ttk.Frame(self)
        bar.pack(fill="x", **pad)
        self.refresh_btn = ttk.Button(bar, text="⟳ Refresh meeting list", command=self._refresh)
        self.refresh_btn.pack(side="left")
        ttk.Label(bar, text="  Search").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._populate())
        ttk.Entry(bar, textvariable=self.search_var, width=24).pack(side="left", padx=4)
        ttk.Label(bar, text="From").pack(side="left")
        self.from_var, self.to_var = tk.StringVar(), tk.StringVar()
        for var in (self.from_var, self.to_var):
            var.trace_add("write", lambda *_: self._populate())
        ttk.Entry(bar, textvariable=self.from_var, width=11).pack(side="left", padx=2)
        ttk.Label(bar, text="To").pack(side="left")
        ttk.Entry(bar, textvariable=self.to_var, width=11).pack(side="left", padx=2)
        ttk.Label(bar, text="(YYYY-MM-DD)  Client").pack(side="left")
        self.client_filter = ttk.Combobox(bar, state="readonly", width=18, values=["All clients"])
        self.client_filter.set("All clients")
        self.client_filter.bind("<<ComboboxSelected>>", lambda e: self._populate())
        self.client_filter.pack(side="left", padx=4)
        self.hide_done_var = tk.BooleanVar(value=self.settings.get("hide_exported", False))
        ttk.Checkbutton(bar, text="Hide exported", variable=self.hide_done_var,
                        command=self._populate).pack(side="left", padx=4)

        sel = ttk.Frame(self)
        sel.pack(fill="x", padx=6)
        ttk.Button(sel, text="Select all shown", command=lambda: self._check_shown(True)).pack(side="left")
        ttk.Button(sel, text="Clear shown", command=lambda: self._check_shown(False)).pack(side="left", padx=4)
        ttk.Button(sel, text="Tick highlighted", command=self._toggle_highlighted).pack(side="left")
        self.count_var = tk.StringVar()
        ttk.Label(sel, textvariable=self.count_var).pack(side="right")

        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, **pad)
        cols = ("chk", "date", "time", "title", "client", "folders", "duration", "status")
        self.tree = ttk.Treeview(table, columns=cols, show="headings", selectmode="extended")
        heads = {"chk": ("✓", 34), "date": ("Date", 120), "time": ("Time", 55), "title": ("Meeting", 360),
                 "client": ("Client", 150), "folders": ("Read AI folder", 130), "duration": ("Min", 50),
                 "status": ("Status", 170)}
        for c, (text, width) in heads.items():
            self.tree.heading(c, text=text, command=(lambda c=c: self._sort_by(c)) if c != "chk" else
                              (lambda: self._check_shown(not self._all_shown_checked())))
            self.tree.column(c, width=width, stretch=c in ("title", "status"), anchor="center" if c == "chk" else "w")
        self.tree.tag_configure("exported", foreground="#2e7d32")
        self.tree.tag_configure("failed", foreground="#c62828")
        self.tree.tag_configure("active", foreground="#888888")
        ysb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<space>", lambda e: (self._toggle_highlighted(), "break")[1])
        self.tree.bind("<Double-1>", self._on_double)

        opts = ttk.LabelFrame(self, text="Export")
        opts.pack(fill="x", **pad)
        row1 = ttk.Frame(opts)
        row1.pack(fill="x", padx=6, pady=3)
        ttk.Label(row1, text="Save to folder").pack(side="left")
        self.out_var = tk.StringVar(value=self.settings.get("out_dir", DEFAULT_OUT))
        out_entry = ttk.Entry(row1, textvariable=self.out_var)
        out_entry.pack(side="left", fill="x", expand=True, padx=4)
        out_entry.bind("<FocusOut>", lambda e: self._reload_index())
        ttk.Button(row1, text="Browse…", command=self._browse).pack(side="left")
        ttk.Button(row1, text="Open folder", command=self._open_folder).pack(side="left", padx=4)
        ttk.Button(row1, text="Rebuild index", command=self._rebuild_index).pack(side="left")

        row2 = ttk.Frame(opts)
        row2.pack(fill="x", padx=6, pady=3)
        s = self.settings
        self.opt_rec = tk.BooleanVar(value=s.get("recording", True))
        self.opt_report = tk.BooleanVar(value=s.get("report", True))
        self.opt_tx = tk.BooleanVar(value=s.get("transcript", True))
        self.opt_json = tk.BooleanVar(value=s.get("raw_json", False))
        self.opt_folders = tk.BooleanVar(value=s.get("client_folders", True))
        for text, var in (("Recording (video)", self.opt_rec), ("Report (.md)", self.opt_report),
                          ("Transcript (.txt)", self.opt_tx), ("Raw data (.json)", self.opt_json),
                          ("Sort into client subfolders", self.opt_folders)):
            ttk.Checkbutton(row2, text=text, variable=var).pack(side="left", padx=(0, 12))
        ttk.Button(row2, text="Client rules…", command=self._rules_dialog).pack(side="right")
        self.internal_var = tk.StringVar(value=s.get("internal_domains", ""))
        ent = ttk.Entry(row2, textvariable=self.internal_var, width=24)
        ent.pack(side="right", padx=4)
        ent.bind("<FocusOut>", lambda e: self._reclassify())
        ent.bind("<Return>", lambda e: self._reclassify())
        ttk.Label(row2, text="Your company domain(s)").pack(side="right")

        prog = ttk.Frame(self)
        prog.pack(fill="x", **pad)
        self.cur_var, self.all_var = tk.StringVar(value="Idle"), tk.StringVar(value="")
        ttk.Label(prog, textvariable=self.cur_var, width=60).grid(row=0, column=0, sticky="w")
        self.cur_bar = ttk.Progressbar(prog, mode="determinate")
        self.cur_bar.grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Label(prog, textvariable=self.all_var, width=60).grid(row=1, column=0, sticky="w")
        self.all_bar = ttk.Progressbar(prog, mode="determinate")
        self.all_bar.grid(row=1, column=1, sticky="ew", padx=6)
        prog.columnconfigure(1, weight=1)
        btns = ttk.Frame(prog)
        btns.grid(row=0, column=2, rowspan=2, padx=4)
        self.dl_btn = ttk.Button(btns, text="⬇ Download selected", command=self._start_export)
        self.dl_btn.pack(fill="x")
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(fill="x", pady=(4, 0))

        logf = ttk.Frame(self)
        logf.pack(fill="x", padx=6, pady=(0, 6))
        self.log_txt = tk.Text(logf, height=6, state="disabled", wrap="word", font=("Consolas", 9))
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log_txt.yview)
        self.log_txt.configure(yscrollcommand=lsb.set)
        self.log_txt.pack(side="left", fill="x", expand=True)
        lsb.pack(side="right", fill="y")

    # ------------------------------------------------------------ helpers

    def log(self, msg):
        core.log.info(msg)
        self.log_txt.configure(state="normal")
        self.log_txt.insert("end", f"{datetime.now():%H:%M:%S}  {msg}\n")
        self.log_txt.see("end")
        self.log_txt.configure(state="disabled")

    def _update_account(self):
        if self.auth.connected:
            self.acct_var.set(f"● Connected to Read AI{' as ' + self.auth.email if self.auth.email else ''}")
        else:
            self.acct_var.set("○ Not connected — click 'Connect account…'")

    def _busy(self, on):
        self.refresh_btn.configure(state="disabled" if on else "normal")
        self.dl_btn.configure(state="disabled" if on else "normal")
        self.cancel_btn.configure(state="normal" if on else "disabled")

    def _run(self, target, *args):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Please wait for the current task to finish (or Cancel it).")
            return
        self.cancel_evt.clear()
        self._busy(True)

        def wrapper():
            try:
                target(*args)
            except core.AuthError as e:
                self.events.put(("auth_error", str(e)))
            except Exception as e:
                core.log.exception("Task failed")
                self.events.put(("log", f"Error: {type(e).__name__}: {e}  (details in {self.log_path})"))
            finally:
                self.events.put(("idle",))
        self.worker = threading.Thread(target=wrapper, daemon=True)
        self.worker.start()

    def _pump(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self.log(ev[1])
                elif kind == "list_progress":
                    self.cur_var.set(f"Loading meeting list… {ev[1]} found")
                    self.cur_bar.configure(mode="indeterminate")
                    self.cur_bar.start(15)
                elif kind == "list_done":
                    self.cur_bar.stop()
                    self.cur_bar.configure(mode="determinate", value=0)
                    self.cur_var.set(f"Loaded {len(ev[1])} meetings")
                    core.save_cache(ev[1])
                    self._load_meetings(ev[1])
                    self.log(f"Meeting list refreshed: {len(ev[1])} meetings")
                elif kind == "status":
                    _, mid, text = ev
                    self.status[mid] = text
                    if text.startswith("✓"):
                        self.exported.add(mid)
                    if self.tree.exists(mid):
                        self.tree.set(mid, "status", text)
                        self.tree.item(mid, tags=self._tags(mid))
                elif kind == "file":
                    _, label, done, total = ev
                    mb = done / 1048576
                    if total:
                        self.cur_bar.configure(mode="determinate", maximum=total, value=done)
                        self.cur_var.set(f"{label}  {mb:,.1f} / {total / 1048576:,.1f} MB")
                    else:
                        self.cur_var.set(f"{label}  {mb:,.1f} MB")
                elif kind == "overall":
                    _, i, n, label = ev
                    self.all_bar.configure(maximum=max(n, 1), value=i)
                    self.all_var.set(f"Meeting {min(i + 1, n)} of {n}: {label}" if i < n else f"Finished {n} meeting(s)")
                    self.cur_bar.configure(value=0)
                    self.cur_var.set(label)
                elif kind == "auth_error":
                    self.log(ev[1])
                    self._update_account()
                    messagebox.showwarning("Read AI connection", ev[1])
                elif kind == "reindexed":
                    self.status.clear()
                    self._reload_index()
                elif kind == "idle":
                    self._busy(False)
                    self.cur_bar.stop()
                    self._update_account()
        except queue.Empty:
            pass
        self.after(100, self._pump)

    # ------------------------------------------------------------ meeting list

    def _load_meetings(self, meetings):
        self.meetings = {m["id"]: m for m in meetings if m.get("id")}
        self.names = core.assign_names(list(self.meetings.values()))
        self.checked &= set(self.meetings)
        self._reload_index(populate=False)
        self._reclassify()

    def _reload_index(self, populate=True):
        self.exported = set(core.read_index(self.out_var.get().strip()))
        if populate:
            self._populate()

    def _classifier(self):
        domains = [d for d in self.internal_var.get().replace(";", ",").split(",") if d.strip()]
        if not domains and "@" in self.auth.email:
            domains = [self.auth.email.rsplit("@", 1)[1]]
        return core.Classifier(domains, core.parse_rules(self.settings.get("client_rules", "")))

    def _reclassify(self):
        clf = self._classifier()
        self.clients = {mid: clf.classify(m) for mid, m in self.meetings.items()}
        values = ["All clients"] + sorted(set(self.clients.values()), key=str.lower)
        self.client_filter.configure(values=values)
        if self.client_filter.get() not in values:
            self.client_filter.set("All clients")
        self._populate()

    def _visible_ids(self):
        q = self.search_var.get().strip().lower()
        client = self.client_filter.get()
        lo, hi = self.from_var.get().strip(), self.to_var.get().strip()
        out = []
        for mid, m in self.meetings.items():
            date = f"{core.meeting_dt(m):%Y-%m-%d}"
            if q and q not in (f"{m.get('title', '')} {self.clients.get(mid, '')} "
                               f"{' '.join(m.get('folders') or [])}").lower():
                continue
            if client != "All clients" and self.clients.get(mid) != client:
                continue
            if (len(lo) == 10 and date < lo) or (len(hi) == 10 and date > hi):
                continue
            if self.hide_done_var.get() and mid in self.exported:
                continue
            out.append(mid)
        col, rev = self.sort
        key = {"date": lambda i: self.meetings[i].get("start_time_ms") or 0,
               "time": lambda i: f"{core.meeting_dt(self.meetings[i]):%H%M}",
               "title": lambda i: (self.meetings[i].get("title") or "").lower(),
               "client": lambda i: self.clients.get(i, "").lower(),
               "folders": lambda i: " ".join(self.meetings[i].get("folders") or []).lower(),
               "duration": lambda i: core.duration_min(self.meetings[i]) or 0,
               "status": lambda i: self._status_text(i)}[col]
        return sorted(out, key=key, reverse=rev)

    def _status_text(self, mid):
        if mid in self.status:
            return self.status[mid]
        if not self.meetings[mid].get("end_time_ms"):
            return "In progress"
        return "✓ Exported" if mid in self.exported else "Available"

    def _tags(self, mid):
        st = self._status_text(mid)
        return ("exported",) if st.startswith("✓") else ("failed",) if st.startswith("✗") else \
            ("active",) if st == "In progress" else ()

    def _populate(self):
        self.tree.delete(*self.tree.get_children())
        for mid in self._visible_ids():
            m = self.meetings[mid]
            dt = core.meeting_dt(m)
            self.tree.insert("", "end", iid=mid, tags=self._tags(mid), values=(
                CHECKED if mid in self.checked else UNCHECKED, f"{dt:%d-%b-%Y}", f"{dt:%H:%M}",
                m.get("title") or "Untitled", self.clients.get(mid, ""), ", ".join(m.get("folders") or []),
                core.duration_min(m) or "", self._status_text(mid)))
        self._update_counts()

    def _update_counts(self):
        shown = len(self.tree.get_children())
        self.count_var.set(f"{len(self.meetings)} meetings · {shown} shown · {len(self.checked)} selected")
        self.dl_btn.configure(text=f"⬇ Download selected ({len(self.checked)})")

    def _sort_by(self, col):
        self.sort = (col, not self.sort[1] if self.sort[0] == col else col in ("date", "duration"))
        self._populate()

    def _set_checked(self, mid, on):
        (self.checked.add if on else self.checked.discard)(mid)
        if self.tree.exists(mid):
            self.tree.set(mid, "chk", CHECKED if on else UNCHECKED)

    def _on_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell" and self.tree.identify_column(event.x) == "#1":
            mid = self.tree.identify_row(event.y)
            if mid:
                self._set_checked(mid, mid not in self.checked)
                self._update_counts()
                return "break"

    def _on_double(self, event):
        mid = self.tree.identify_row(event.y)
        if mid and self.tree.identify_column(event.x) != "#1":
            self._set_checked(mid, mid not in self.checked)
            self._update_counts()

    def _toggle_highlighted(self):
        sel = self.tree.selection()
        on = not all(mid in self.checked for mid in sel)
        for mid in sel:
            self._set_checked(mid, on)
        self._update_counts()

    def _all_shown_checked(self):
        shown = self.tree.get_children()
        return bool(shown) and all(mid in self.checked for mid in shown)

    def _check_shown(self, on):
        for mid in self.tree.get_children():
            self._set_checked(mid, on)
        self._update_counts()

    def _refresh(self):
        if not self.auth.connected:
            self._connect_dialog()
            return

        def work():
            fetched = []
            for page in self.api.iter_meeting_pages():
                if self.cancel_evt.is_set():
                    self.events.put(("log", "Refresh cancelled — keeping the previous list."))
                    return
                fetched.extend(page)
                self.events.put(("list_progress", len(fetched)))
            self.events.put(("list_done", fetched))
        self.log("Fetching meeting list from Read AI (10 per request, rate-limited)…")
        self._run(work)

    # ------------------------------------------------------------ export

    def _options(self):
        return core.ExportOptions(out_dir=self.out_var.get().strip(), recording=self.opt_rec.get(),
                                  report=self.opt_report.get(), transcript=self.opt_tx.get(),
                                  raw_json=self.opt_json.get(), client_folders=self.opt_folders.get())

    def _start_export(self):
        opts = self._options()
        ids = [mid for mid in self._visible_ids() if mid in self.checked] + \
              [mid for mid in self.checked if not self.tree.exists(mid)]
        if not ids:
            messagebox.showinfo("Nothing selected", "Tick the meetings you want (click the ☐ column, "
                                "or highlight rows and press Space), then click Download.")
            return
        if not opts.out_dir:
            messagebox.showwarning("No folder", "Choose a folder to save into.")
            return
        if not (opts.recording or opts.report or opts.transcript or opts.raw_json):
            messagebox.showwarning("Nothing to export", "Tick at least one of Recording / Report / Transcript.")
            return
        os.makedirs(opts.out_dir, exist_ok=True)
        self._save_settings()
        names, clients = dict(self.names), dict(self.clients)
        meetings = [self.meetings[mid] for mid in ids]

        def work():
            ok = failed = 0
            n = len(meetings)
            for i, m in enumerate(meetings):
                if self.cancel_evt.is_set():
                    break
                label = names[m["id"]]
                self.events.put(("overall", i, n, label))
                self.events.put(("status", m["id"], "Downloading…"))
                try:
                    row, notes = core.export_meeting(
                        self.api, m, names[m["id"]], clients[m["id"]], opts,
                        progress=lambda d, t, label=label: self.events.put(("file", "Recording: " + label, d, t)),
                        cancel=self.cancel_evt)
                    core.update_index(opts.out_dir, [row])
                    missing = [x for x in notes if x.startswith("no ")]
                    self.events.put(("status", m["id"], "✓ Exported" + (f" ({', '.join(missing)})" if missing else "")))
                    self.events.put(("log", f"✓ {label} [{clients[m['id']]}] — {', '.join(notes)}"))
                    ok += 1
                except core.Cancelled:
                    self.events.put(("status", m["id"], "Cancelled"))
                    break
                except core.AuthError:
                    self.events.put(("status", m["id"], "✗ Not signed in"))
                    raise
                except Exception as e:
                    core.log.exception("Export failed for %s", m["id"])
                    failed += 1
                    self.events.put(("status", m["id"], "✗ Failed"))
                    self.events.put(("log", f"✗ {label}: {e}"))
            self.events.put(("overall", ok + failed, ok + failed, ""))
            self.events.put(("log", f"Done: {ok} exported, {failed} failed"
                                    f"{', cancelled' if self.cancel_evt.is_set() else ''}. "
                                    f"Index: {os.path.join(opts.out_dir, core.INDEX_NAME)}"))
        self.log(f"Exporting {len(ids)} meeting(s) to {opts.out_dir}")
        self._run(work)

    def _rebuild_index(self):
        out_dir = self.out_var.get().strip()
        if not os.path.isdir(out_dir):
            messagebox.showwarning("No folder", "The save folder doesn't exist yet.")
            return
        cached = list(self.meetings.values())

        def work():
            stats = core.rebuild_index(out_dir, cached, progress=lambda i, n: self.events.put(
                ("overall", i, n, "Re-indexing folder…")))
            self.events.put(("overall", stats["meetings"], stats["meetings"], ""))
            self.events.put(("log", f"Index rebuilt: {stats['meetings']} meetings in {stats['clients']} client folders"
                                    f" ({stats['removed']} removed, {stats['transcripts_reordered']} transcripts put in order)."
                                    f" Wrote {core.MD_INDEX_NAME} and {core.JSON_INDEX_NAME}."))
            self.events.put(("reindexed",))
        self.log(f"Re-indexing {out_dir}…")
        self._run(work)

    def _cancel(self):
        self.cancel_evt.set()
        self.cur_var.set("Cancelling…")

    # ------------------------------------------------------------ dialogs

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.out_var.get() or os.path.expanduser("~"),
                                    title="Choose where to save meetings")
        if d:
            self.out_var.set(os.path.normpath(d))
            self._reload_index()

    def _open_folder(self):
        d = self.out_var.get().strip()
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def _rules_dialog(self):
        win = tk.Toplevel(self)
        win.title("Client rules")
        win.transient(self)
        win.geometry("560x380")
        txt = tk.Text(win, wrap="none", font=("Consolas", 10))
        txt.pack(fill="both", expand=True, padx=8, pady=8)
        txt.insert("1.0", self.settings.get("client_rules") or RULES_HELP)

        def save():
            self.settings["client_rules"] = txt.get("1.0", "end").rstrip() + "\n"
            self._save_settings()
            self._reclassify()
            win.destroy()
        ttk.Button(win, text="Save", command=save).pack(side="right", padx=8, pady=(0, 8))
        ttk.Button(win, text="Cancel", command=win.destroy).pack(side="right", pady=(0, 8))

    def _connect_dialog(self):
        if getattr(self, "_connect_win", None) and self._connect_win.winfo_exists():
            self._connect_win.lift()
            return
        win = self._connect_win = tk.Toplevel(self)
        win.title("Connect your Read AI account")
        win.transient(self)
        win.geometry("620x430")
        f = ttk.Frame(win, padding=14)
        f.pack(fill="both", expand=True)
        wrap = 580
        cancel_evt = threading.Event()
        state = {"url": None, "running": False}

        ttk.Label(f, text="Sign in to Read AI", font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ttk.Label(f, wraplength=wrap, justify="left", text=(
            "Click the button below. Your browser opens Read AI's login page — sign in the way you normally do "
            "(Google, Microsoft or SSO) and click 'Allow Access'. The app connects automatically.")).pack(anchor="w", pady=(4, 8))
        row = ttk.Frame(f)
        row.pack(fill="x")
        sign_btn = ttk.Button(row, text="🔑  Sign in with Read AI")
        sign_btn.pack(side="left")
        reopen_btn = ttk.Button(row, text="Open login page again", state="disabled",
                                command=lambda: state["url"] and webbrowser.open(state["url"]))
        reopen_btn.pack(side="left", padx=6)
        status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=status_var, wraplength=wrap, justify="left",
                  foreground="#1565c0").pack(anchor="w", pady=8)

        ttk.Separator(f).pack(fill="x", pady=6)
        ttk.Label(f, wraplength=wrap, justify="left", text=(
            "Browser didn't come back to the app? After signing in, copy the full address from the browser's "
            "address bar (it contains 'code=') and paste it here:")).pack(anchor="w")
        paste_row = ttk.Frame(f)
        paste_row.pack(fill="x", pady=4)
        paste_var = tk.StringVar()
        ttk.Entry(paste_row, textvariable=paste_var).pack(side="left", fill="x", expand=True)
        ttk.Label(f, wraplength=wrap, justify="left", foreground="#666666", text=(
            "Tip: with company SSO, if you end up on a Read AI page instead of the consent screen, "
            "click 'Open login page again' — you'll already be signed in.")).pack(anchor="w", pady=(10, 0))

        def ui(fn):
            self.after(0, lambda: win.winfo_exists() and fn())

        def connected():
            self._update_account()
            self._reclassify()
            self.log("Connected to Read AI.")
            win.destroy()
            if messagebox.askyesno("Connected", "Connected! Load your meeting list now?"):
                self._refresh()

        def failed(msg):
            state["running"] = False
            sign_btn.configure(state="normal", text="🔑  Try again")
            status_var.set("✗ " + msg)
            self.log("Sign-in failed: " + msg)

        def worker():
            try:
                self.auth.sign_in(cancel=cancel_evt, on_url=lambda u: state.update(url=u))
            except core.AuthError as e:
                ui(lambda: failed(str(e)))
            except Exception as e:
                core.log.exception("Sign-in failed")
                ui(lambda: failed(f"{type(e).__name__}: {e}"))
            else:
                ui(connected)

        def start():
            if state["running"]:
                return
            state["running"] = True
            cancel_evt.clear()
            sign_btn.configure(state="disabled")
            reopen_btn.configure(state="normal")
            status_var.set("Waiting for you to sign in and click 'Allow Access' in the browser…")
            threading.Thread(target=worker, daemon=True).start()

        def use_pasted():
            try:
                self.auth.finish_from_text(paste_var.get())
            except Exception as e:
                core.log.warning("Pasted sign-in failed: %s", e)
                messagebox.showerror("Could not connect", str(e), parent=win)
                return
            cancel_evt.set()
            connected()

        def close():
            cancel_evt.set()
            win.destroy()
        sign_btn.configure(command=start)
        ttk.Button(paste_row, text="Connect", command=use_pasted).pack(side="left", padx=4)
        win.protocol("WM_DELETE_WINDOW", close)

    def _disconnect(self):
        if messagebox.askyesno("Disconnect", "Sign this app out of Read AI? (Downloaded files are kept.)"):
            self.auth.disconnect()
            self._update_account()
            self.log("Disconnected from Read AI.")

    # ------------------------------------------------------------ persistence

    def _save_settings(self):
        self.settings.update(out_dir=self.out_var.get().strip(), recording=self.opt_rec.get(),
                             report=self.opt_report.get(), transcript=self.opt_tx.get(),
                             raw_json=self.opt_json.get(), client_folders=self.opt_folders.get(),
                             internal_domains=self.internal_var.get().strip(),
                             hide_exported=self.hide_done_var.get(), geometry=self.geometry())
        core.save_settings(self.settings)

    def _on_close(self):
        if self.worker and self.worker.is_alive() and not messagebox.askyesno(
                "Quit?", "A download is in progress. Quit anyway? (Partial files are discarded.)"):
            return
        self.cancel_evt.set()
        self._save_settings()
        self.destroy()


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()
