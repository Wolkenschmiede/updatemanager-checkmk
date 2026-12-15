"""Einfache Terminal-Dialoge: Fragen, Ja/Nein, Auswahlmenüs, Tabellen."""
import getpass
import os
import shutil
import subprocess

from .common import bold, cyan, dim, red, strip_ansi, yellow


class Abort(Exception):
    """Benutzer hat abgebrochen (Strg+C / Strg+D)."""


def _input(prompt, secret=False):
    try:
        return getpass.getpass(prompt) if secret else input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        raise Abort()


def ask(label, default=None, required=True, validate=None, secret=False):
    while True:
        shown = "" if default in (None, "") or secret else f" [{default}]"
        v = _input(f"{label}{shown}: ", secret).strip()
        if not v and default not in (None,):
            v = str(default)
        if not v and required:
            print(red("  Eingabe erforderlich"))
            continue
        if validate and (v or required):
            err = validate(v)
            if err:
                print(red(f"  {err}"))
                continue
        return v


def ask_int(label, default, lo=None, hi=None):
    def check(s):
        if not s.lstrip("-").isdigit():
            return "Bitte eine Zahl eingeben"
        n = int(s)
        if lo is not None and n < lo:
            return f"Mindestens {lo}"
        if hi is not None and n > hi:
            return f"Höchstens {hi}"
        return None
    return int(ask(label, default, validate=check))


def ask_yes(label, default=True):
    hint = "J/n" if default else "j/N"
    while True:
        v = _input(f"{label} [{hint}]: ").strip().lower()
        if not v:
            return default
        if v in ("j", "ja", "y", "yes"):
            return True
        if v in ("n", "nein", "no"):
            return False
        print(red("  Bitte j oder n"))


def ask_choice(label, options, default=None):
    """options: Liste von (wert, beschreibung)."""
    for i, (val, desc) in enumerate(options, 1):
        mark = " (aktuell)" if val == default else ""
        print(f"  {i}) {desc}{dim(mark)}")
    d = next((str(i) for i, (val, _) in enumerate(options, 1) if val == default), None)
    n = ask(label, d, validate=lambda s: None if s.isdigit() and 1 <= int(s) <= len(options)
            else f"1-{len(options)}")
    return options[int(n) - 1][0]


def header(title):
    width = min(shutil.get_terminal_size((80, 20)).columns, 78)
    print()
    print(bold(cyan(f"── {title} " + "─" * max(0, width - len(title) - 4))))


def menu(title, items, back="Zurück", info=None, help=None):
    """items: Liste von (taste, text) oder (taste, text, erklärung). Liefert die Taste oder None (= zurück).
    help: kurze Hilfe zu diesem Menü (Zeilen) – erscheint mit '?'."""
    keys = {}
    width = max([len(str(it[1])) for it in items if it[0] is not None and len(it) > 2] or [0])
    while True:
        header(title)
        if info:
            for line in info:
                print(f"  {line}")
            print()
        for it in items:
            key, text = it[0], it[1]
            if key is None:
                print(f"  {dim(text)}" if text else "")
                continue
            keys[str(key).lower()] = key
            desc = it[2] if len(it) > 2 and it[2] else ""
            pad = " " * max(1, width - len(strip_ansi(str(text))) + 2)
            print(f"  {bold(key)}) {text}" + (f"{pad}{dim(desc)}" if desc else ""))
        if help:
            print(f"  {bold('?')}) {dim('Hilfe zu diesem Menü')}")
        print(f"  {bold('0')}) {back}")
        while True:
            v = _input("Auswahl: ").strip().lower()
            if not v:                       # nur Enter: einfach erneut fragen
                continue
            if v in ("0", "q"):
                return None
            if v in keys:
                return keys[v]
            if v == "?" and help:
                print()
                for line in help:
                    print(f"  {line}")
                pause()
                break                       # Menue neu anzeigen
            print(red("  Ungültige Auswahl" + (" – ? zeigt die Hilfe" if help else "")))


def table(headers, rows, indent="  "):
    rows = [[str(c) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(strip_ansi(c)))

    def fmt(cells):
        return indent + "  ".join(c + " " * (widths[i] - len(strip_ansi(c))) for i, c in enumerate(cells))
    print(bold(fmt(headers)))
    print(indent + "  ".join("─" * w for w in widths))
    for r in rows:
        print(fmt(r))
    if not rows:
        print(indent + dim("(keine Einträge)"))


def pause():
    try:
        input(dim("\n[Enter] weiter ... "))
    except (EOFError, KeyboardInterrupt):
        print()


def page(path):
    """Datei anzeigen – mit less, falls vorhanden und Terminal interaktiv."""
    if os.isatty(1) and shutil.which("less"):
        print(dim("Blättern: Leertaste/Pfeiltasten   Suchen: /Begriff   Beenden: q"))
        try:
            subprocess.call(["less", "-R", "-F", "-P", "Leertaste = weiter, q = beenden", str(path)])
        except KeyboardInterrupt:
            pass
    else:
        print(open(path, encoding="utf-8").read())


def warn_box(lines):
    print()
    for line in lines:
        print(yellow(f"  ! {line}"))
