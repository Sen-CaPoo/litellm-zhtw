"""Build-time patcher: inline the selected UI translation into LiteLLM HTML.

Runs INSIDE the litellm docker image (see Dockerfile).
"""

import json
import os
import pathlib
import re

import litellm

PKG = pathlib.Path(litellm.__file__).parent
OUT = PKG / "proxy" / "_experimental" / "out"
# Images that run as non-root (every image since v1.111) serve this copy instead of OUT.
RUNTIME_UI = pathlib.Path("/var/lib/litellm/ui")
UI_DIRS = [OUT] + ([RUNTIME_UI] if (RUNTIME_UI / "index.html").exists() else [])
HERE = pathlib.Path(__file__).parent

LANGUAGES = {
    "en": ("en", "dict.en.json"),
    "ja": ("ja", "dict.ja.json"),
    "ko": ("ko", "dict.ko.json"),
    "zh-cn": ("zh-Hans", "dict.zh-CN.json"),
    # Keep dict.json as the zh-TW filename for backward compatibility.
    "zh-tw": ("zh-Hant", "dict.json"),
}
# Shown in the account menu's language picker in place of "English", whose text we replace.
LANGUAGE_NAMES = {"ja": "日本語", "ko": "한국어", "zh-Hans": "简体中文", "zh-Hant": "正體中文"}


def selected_language():
    requested = os.environ.get("LITELLM_UI_LANG", "zh-TW").strip()
    normalized = requested.replace("_", "-").lower()
    if normalized not in LANGUAGES:
        choices = ", ".join(("en", "ja", "ko", "zh-CN", "zh-TW"))
        raise ValueError(
            f"Unsupported LITELLM_UI_LANG={requested!r}. Choose one of: {choices}"
        )
    html_lang, filename = LANGUAGES[normalized]
    return requested, html_lang, HERE / filename


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate dictionary key: {key!r}")
        result[key] = value
    return result


language, html_lang, dict_path = selected_language()
dict_data = json.loads(
    dict_path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicate_keys
)
if not isinstance(dict_data, dict) or not all(
    isinstance(key, str) and isinstance(value, str) for key, value in dict_data.items()
):
    raise TypeError(f"{dict_path.name} must be a JSON object containing string values")

# --- 1) i18next English resource bundle ---
# Since v1.110 the dashboard text lives in one JSON.parse('{...}') literal of i18next
# templates ("{{count}} models"), which the DOM translator below cannot match once rendered.
RESOURCE = re.compile(r"JSON\.parse\('(\{(?:[^'\\]|\\.)*\})'\)")
DISPLAY_NAME = re.compile(
    r'new Intl\.DisplayNames\(\[\w+\],\{type:"language"\}\)\.of\((\w+)\)'
)
MIN_RESOURCE_CHARS = 100_000


def translate(text):
    """Look up a resource value like inject.js does: exact, then whitespace-normalized."""
    if text in dict_data:
        return dict_data[text]
    core = dict_data.get(" ".join(text.split()))
    if core is None:
        return None
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()) :]
    return lead + core.strip() + trail


def translate_tree(node, stats):
    if isinstance(node, dict):
        return {key: translate_tree(value, stats) for key, value in node.items()}
    if not isinstance(node, str):
        return node
    translated = translate(node)
    stats["total"] += 1
    stats["hit"] += translated is not None
    return node if translated is None else translated


def patch_resource(match, stats):
    literal = match.group(1)
    if len(literal) < MIN_RESOURCE_CHARS:
        return match.group(0)
    # single-quoted JS string body -> JSON string body
    body = re.sub(
        r'\\.|"', lambda m: {"\\'": "'", '"': '\\"'}.get(m.group(0), m.group(0)), literal
    )
    found = {"total": 0, "hit": 0}
    tree = translate_tree(json.loads(json.loads(f'"{body}"')), found)
    if found["hit"] * 2 < found["total"]:
        return match.group(0)  # one of LiteLLM's own non-English locales
    stats.update(found)
    payload = json.dumps(tree, ensure_ascii=False, separators=(",", ":"))
    return f"JSON.parse({json.dumps(payload, ensure_ascii=False)})"


if html_lang != "en":
    for ui_dir in UI_DIRS:
        stats = {}
        uses_i18next = False
        for f in ui_dir.rglob("*.js"):
            source = f.read_text(encoding="utf-8")
            uses_i18next = uses_i18next or "NO_I18NEXT_INSTANCE" in source
            patched = RESOURCE.sub(lambda m: patch_resource(m, stats), source)
            patched = DISPLAY_NAME.sub(
                lambda m: f'("en"==={m.group(1)}?"{LANGUAGE_NAMES[html_lang]}":{m.group(0)})',
                patched,
            )
            if patched != source:
                f.write_text(patched, encoding="utf-8")
        print(f"i18n: {ui_dir}: translated {stats.get('hit', 0)}/{stats.get('total', 0)} resource strings")
        assert stats or not uses_i18next, "i18next resource bundle not found — UI build changed?"

# --- 2) inline translator into all exported HTML files ---
inject = (HERE / "inject.js").read_text(encoding="utf-8")
# i18next templates never appear verbatim in the DOM
dom_dict = {key: value for key, value in dict_data.items() if "{{" not in key}
payload = json.dumps(dom_dict, ensure_ascii=False, separators=(",", ":"))
js = inject.replace("__I18N_DICT__", payload)
js = js.replace("__I18N_HTML_LANG__", json.dumps(html_lang))
if "__I18N_" in js:
    raise ValueError("unresolved i18n placeholder in inject.js")
# never emit a literal "</" inside the inline <script> (would close it early);
# "<\/" is identical to "</" inside JS/JSON strings
js = js.replace("</", "<\\/")
snippet = '<script id="litellm-i18n">' + js + "</script>"
LOADING = "Loading dashboard…"

count = 0
for f in (page for ui_dir in UI_DIRS for page in ui_dir.rglob("*.html")):
    s = f.read_text(encoding="utf-8")
    if "litellm-i18n" in s:
        continue
    s = re.sub(
        r'(<html\b[^>]*\blang=)(["\'])en\2',
        lambda match: f'{match.group(1)}"{html_lang}"',
        s,
        count=1,
        flags=re.IGNORECASE,
    )
    # The only pre-rendered text; it must match the translated bundle or React fails to hydrate.
    s = s.replace(f">{LOADING}<", f">{dict_data.get(LOADING, LOADING)}<")
    if "</body>" in s:
        s = s.replace("</body>", snippet + "</body>", 1)
    else:
        s += snippet
    f.write_text(s, encoding="utf-8")
    count += 1
print(
    f"i18n: language={language}, patched {count} html files, "
    f"dict entries={len(dict_data)}"
)
assert count > 0, "no html files patched — UI path changed?"

# --- 3) legacy python-rendered login form ---
login_py = PKG / "proxy" / "common_utils" / "html_forms" / "ui_login.py"
if login_py.exists():
    s = login_py.read_text(encoding="utf-8")
    s = s.replace('<html lang="en">', f'<html lang="{html_lang}">')

    def tr(source):
        return dict_data.get(source, source)

    for source, target in (
        ("<title>LiteLLM Login</title>", f"<title>{tr('LiteLLM Login')}</title>"),
        ("<h2>Login</h2>", f"<h2>{tr('Login')}</h2>"),
        ("Access your LiteLLM Admin UI.", tr("Access your LiteLLM Admin UI.")),
        ("Default Credentials", tr("Default Credentials")),
        (
            "By default, Username is <code>admin</code> and Password is your set LiteLLM Proxy <code>MASTER_KEY</code>.",
            tr(
                "By default, Username is <code>admin</code> and Password is your set LiteLLM Proxy <code>MASTER_KEY</code>."
            ),
        ),
        (
            'Need to set UI credentials or SSO? <a href="https://docs.litellm.ai/docs/proxy/ui" target="_blank">Check the documentation</a>.',
            tr(
                'Need to set UI credentials or SSO? <a href="https://docs.litellm.ai/docs/proxy/ui" target="_blank">Check the documentation</a>.'
            ),
        ),
        (">Username<", f">{tr('Username')}<"),
        (">Password<", f">{tr('Password')}<"),
        (
            'placeholder="Enter your username"',
            f'placeholder="{tr("Enter your username")}"',
        ),
        (
            'placeholder="Enter your password"',
            f'placeholder="{tr("Enter your password")}"',
        ),
        (">Show password<", f">{tr('Show password')}<"),
        ('value="Login"', f'value="{tr("Login")}"'),
    ):
        s = s.replace(source, target)
    login_py.write_text(s, encoding="utf-8")
    print(f"i18n: patched legacy login form ({language})")
