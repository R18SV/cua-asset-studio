"""Check 5 — imperative text a language switch would leave frozen.

A XAML binding re-reads on SetLang; `X.Text = L.I.T(...)` does not. Any method doing the latter must be
re-run from RefreshLocalizedText(), or its text stays in whatever language was active when it last ran.
This is the check that would have caught the size/morph/collider hints staying English after a switch.
"""
import re, io, os

ROOT = r'F:\VAM\Tools\AssetCuaStudio'
cs = io.open(os.path.join(ROOT, 'MainWindow.xaml.cs'), encoding='utf-8').read()

# crude but adequate C# method-body extractor: signature line, then brace matching
methods = {}
for m in re.finditer(r'(?m)^\s*(?:private|public|internal|protected)[^\n(]*?\s(\w+)\s*\([^)]*\)\s*$', cs):
    i = cs.find('{', m.end())
    if i < 0:
        continue
    depth, j = 0, i
    while j < len(cs):
        if cs[j] == '{':
            depth += 1
        elif cs[j] == '}':
            depth -= 1
            if depth == 0:
                break
        j += 1
    methods[m.group(1)] = cs[i:j]

# Both parts must be in the SAME statement. Matching them anywhere in the method flags any method that
# happens to contain a transient SetStatus(L.I.T(...)) alongside an unrelated .Text assignment — and a
# check that cries wolf gets ignored, which is worse than not having it.
STMT = re.compile(r'\.(?:Text|Content|Header|ToolTip)\s*=[^;]*L\.I\.T\(', re.S)
offenders = sorted(n for n, b in methods.items() if STMT.search(b))

refresher = methods.get('RefreshLocalizedText')
print("=== 5. frozen-on-language-switch ===")
if refresher is None:
    print("   !! RefreshLocalizedText() not found — every one of these is frozen:")
    print("     ", offenders)
    raise SystemExit(1)

called = set(re.findall(r'(\w+)\s*\(', refresher))
for c in list(called):                       # one level of indirection is enough here
    called |= set(re.findall(r'(\w+)\s*\(', methods.get(c, '')))

missing = [n for n in offenders if n not in called and n != 'RefreshLocalizedText']
print("   methods assigning localized text :", offenders)
print("   reached by RefreshLocalizedText  :", sorted(n for n in offenders if n in called))
print("   FROZEN (not reached)             :", missing or "none")
raise SystemExit(1 if missing else 0)
