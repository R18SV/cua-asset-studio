"""Localization audit for Asset CUA Studio.

Three separate failure modes, three separate checks — a key can exist in English and be missing
elsewhere, a key can exist everywhere and be used nowhere, and a string can never have been a key
at all (hardcoded in XAML / C# / the preview HTML). Only the third kind is invisible to a key diff.
"""
import re, io, os, sys, json
from collections import OrderedDict

ROOT = r'F:\VAM\Tools\AssetCuaStudio'
L = io.open(os.path.join(ROOT, 'L.cs'), encoding='utf-8').read()

# ---------- 1. key coverage per language ----------
# each language block starts with a dictionary literal; capture blocks by their marker comment/var
blocks = OrderedDict()
# language tables are `["en"] = new() { ... }` entries inside _tables
tbl = L[L.index('_tables = new()'):]
starts = [(m.start(), m.group(1)) for m in re.finditer(r'\["([a-zA-Z-]+)"\]\s*=\s*new\(\)', tbl)]
for i, (pos, code) in enumerate(starts):
    end = starts[i + 1][0] if i + 1 < len(starts) else len(tbl)
    blocks[code] = set(re.findall(r'\["([A-Za-z0-9_]+)"\]\s*=', tbl[pos + 20:end]))

names = list(blocks)
print("=== 1. key coverage ===")
print("   language blocks found:", names, [len(blocks[n]) for n in names])
if names:
    base = blocks[names[0]]
    for n in names[1:]:
        missing = sorted(base - blocks[n])
        extra = sorted(blocks[n] - base)
        print(f"   {n:10s} missing {len(missing)}: {missing}")
        if extra: print(f"   {n:10s} extra   {len(extra)}: {extra}")
all_keys = set().union(*blocks.values()) if blocks else set()

# ---------- 2. keys defined but never used ----------
src = ''
for f in ('MainWindow.xaml', 'MainWindow.xaml.cs', 'App.xaml.cs'):
    p = os.path.join(ROOT, f)
    if os.path.exists(p): src += io.open(p, encoding='utf-8').read()
used = set(re.findall(r'L\.I\.T\("([A-Za-z0-9_]+)"\)', src)) | set(re.findall(r'Binding \[([A-Za-z0-9_]+)\]', src))
print("\n=== 2. defined but unused (dead keys) ===")
print("   ", sorted(all_keys - used) or "none")
print("=== 2b. used but NOT defined (would render blank!) ===")
print("   ", sorted(used - all_keys) or "none")

# ---------- 3. hardcoded user-facing text ----------
print("\n=== 3. hardcoded strings (never localized at all) ===")
xaml = io.open(os.path.join(ROOT, 'MainWindow.xaml'), encoding='utf-8').read()
hard = []
for m in re.finditer(r'(Text|Content|Header|ToolTip|PlaceholderText)="([^"{][^"]*)"', xaml):
    v = m.group(2).strip()
    if not v or v in ('✕', '●', '↶', '↷'): continue
    if re.fullmatch(r'[\d\s.,:%°/x-]+', v): continue
    line = xaml[:m.start()].count('\n') + 1
    hard.append(('MainWindow.xaml', line, m.group(1), v))
for f, line, attr, v in hard:
    print(f"   {f}:{line}  {attr}=\"{v}\"")

cs = io.open(os.path.join(ROOT, 'MainWindow.xaml.cs'), encoding='utf-8').read()
print("\n   -- C# user-facing calls with a literal instead of L.I.T --")
for m in re.finditer(r'(SetStatus|Warn|Success)\(\s*"([^"]{3,})"', cs):
    line = cs[:m.start()].count('\n') + 1
    print(f"   MainWindow.xaml.cs:{line}  {m.group(1)}(\"{m.group(2)}\")")

# ---------- 4. preview.html UI text ----------
print("\n=== 4. preview.html in-canvas UI text ===")
pv = io.open(os.path.join(ROOT, 'web', 'preview.html'), encoding='utf-8').read()
body = pv.split('</style>')[1].split('<script>')[0]
for m in re.finditer(r'>([^<>{}\n]+)<', body):
    v = m.group(1).strip()
    if not v or re.fullmatch(r'[\d\s.,:%°/x⏸▶⟲↶↷-]+', v): continue
    line = pv[:m.start()].count('\n') + 1
    print(f"   preview.html:{line}  text  \"{v}\"")
for m in re.finditer(r'(title|placeholder)="([^"]+)"', body):
    line = pv[:m.start()].count('\n') + 1
    print(f"   preview.html:{line}  {m.group(1)}  \"{m.group(2)}\"")
for m in re.finditer(r'<option value="[^"]*">([^<]+)</option>', body):
    line = pv[:m.start()].count('\n') + 1
    print(f"   preview.html:{line}  option \"{m.group(1)}\"")
# strings assigned to DOM text from JS
scr = pv.split('<script>')[-1]
for m in re.finditer(r'(textContent|innerHTML)\s*=\s*[\'"]([^\'"]{2,})[\'"]', scr):
    line = pv[:pv.index('<script>') + m.start()].count('\n') + 1
    print(f"   preview.html:{line}  js {m.group(1)} \"{m.group(2)}\"")


