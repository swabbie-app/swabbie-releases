#!/usr/bin/env python3
"""Сборка сайта Swabbie из текстов site/content.<язык>.json и вёрстки site/template.html.
Только стандартная библиотека Python; для WebP-копий скриншотов — cwebp (brew install webp).
Контракт для авторов текстов — site/AGENTS.md.

  python3 site/build.py           — проверить все тексты и собрать сайт: /<язык>/index.html, /<язык>/thanks/,
                                    /<язык>/activate/, /<язык>/privacy/, /<язык>/terms/, переадресации на них, /sitemap.xml;
                                    рядом с каждым скриншотом PNG — его WebP-копия (новая или обновлённая, если PNG свежее)
  python3 site/build.py --check   — только проверить, ничего не записывая (WebP-копии должны уже быть)
  python3 site/build.py langs     — коды языков сайта по одному в строке (порядок — как в приложении)

Код выхода 1 и список ошибок, если хоть один файл не прошёл проверку; тогда ничего не записывается.
"""
import concurrent.futures, html, json, os, pathlib, re, shutil, struct, subprocess, sys

SITE = pathlib.Path(__file__).resolve().parent
ROOT = SITE.parent
BASE_URL = "https://swabbie.app/"
# Ссылка на оплату полной версии без ID покупателя (путь 2 — покупка на сайте, флоу F-003). Пока — песочница
# RevenueCat; боевую ссылку подставляют при включении продаж (F-003, часть F). Сервис оплаты возвращает на
# {BASE_URL}thanks/ с параметрами redeem_url и app_user_id.
PURCHASE_URL = "https://pay.rev.cat/fziiqraefyujtzus/"                # боевая ссылка (предложение «live»), F-002
# Сразу Stripe Checkout, без страницы RevenueCat с ценой в основной валюте (USD): валюту на оплате выбирает Stripe по месту
# оплаты, поэтому промежуточная страница с «$9.99» сбивала бы покупателя из зоны евро (F-007, проверено в песочнице).
PURCHASE_QUERY = "?package_id=%24rc_lifetime"
# Страницы одного языка: путь внутри /<язык>/ и признак для шаблона. thanks/ поисковикам не показываем.
PAGES = [("", "page_home"), ("thanks/", "page_thanks"), ("activate/", "page_activate"),
         ("privacy/", "page_privacy"), ("terms/", "page_terms")]          # privacy, terms — F-002

# Языки — тот же список и порядок (по числу носителей), что AppLanguage.all в приложении и LANGUAGES в
# scripts/l10n.py основного репозитория; release.sh сверяет их. Самоназвание и локаль для og:locale.
LANGUAGES = [
    ("en", "English", "en_US"), ("zh-Hans", "简体中文", "zh_CN"), ("hi", "हिन्दी", "hi_IN"),
    ("es", "Español", "es_ES"), ("fr", "Français", "fr_FR"), ("bn", "বাংলা", "bn_BD"),
    ("pt-BR", "Português (Brasil)", "pt_BR"), ("ru", "Русский", "ru_RU"), ("id", "Bahasa Indonesia", "id_ID"),
    ("de", "Deutsch", "de_DE"), ("ja", "日本語", "ja_JP"), ("mr", "मराठी", "mr_IN"), ("vi", "Tiếng Việt", "vi_VN"),
    ("te", "తెలుగు", "te_IN"), ("tr", "Türkçe", "tr_TR"), ("ta", "தமிழ்", "ta_IN"), ("zh-Hant", "繁體中文", "zh_TW"),
    ("ko", "한국어", "ko_KR"), ("it", "Italiano", "it_IT"), ("th", "ไทย", "th_TH"), ("pl", "Polski", "pl_PL"),
    ("uk", "Українська", "uk_UA"), ("nl", "Nederlands", "nl_NL"), ("sv", "Svenska", "sv_SE"), ("cs", "Čeština", "cs_CZ"),
    ("da", "Dansk", "da_DK"), ("fi", "Suomi", "fi_FI"), ("nb", "Norsk bokmål", "nb_NO"),
]
CODES = [c for c, _, _ in LANGUAGES]
SOURCE = "en"                                # исходный язык: с ним сверяются переводы
THEMES = ("light", "dark")
PLACEHOLDER = re.compile(r"\{[a-z]+\}")


# ---------- Проверка по JSON Schema (подмножество draft 2020-12, которым пользуется content.schema.json) ----------

def validate(value, schema, root, path="$"):
    if "$ref" in schema:                       # в 2020-12 соседние ключи ($ref + maxLength) тоже действуют
        ref = schema["$ref"]
        assert ref.startswith("#/$defs/"), ref
        rest = {k: v for k, v in schema.items() if k != "$ref"}
        errs = validate(value, root["$defs"][ref[8:]], root, path)
        return errs or validate(value, rest, root, path)
    errs = []
    t = schema.get("type")
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool}
    if t == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return [f"{path}: ожидается целое число"]
    elif t and not isinstance(value, kinds[t]):
        return [f"{path}: ожидается {t}"]
    if "const" in schema and value != schema["const"]:
        errs.append(f"{path}: должно быть {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: одно из {schema['enum']}")
    if isinstance(value, str):
        if len(value.strip()) < schema.get("minLength", 0):
            errs.append(f"{path}: пустая строка")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: длиннее {schema['maxLength']} символов ({len(value)})")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append(f"{path}: не подходит под {schema['pattern']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errs.append(f"{path}: нужно не меньше {schema['minItems']} элементов")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: нужно не больше {schema['maxItems']} элементов")
        if "items" in schema:
            for i, v in enumerate(value):
                errs += validate(v, schema["items"], root, f"{path}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: нет поля {k!r}")
        for k, v in value.items():
            if k in props:
                errs += validate(v, props[k], root, f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: лишнее поле {k!r}")
    return errs


def leaves(value, path="$"):
    """Все строки документа с путями."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from leaves(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from leaves(v, f"{path}[{i}]")
    elif isinstance(value, str):
        yield path, value


def check_against_source(content, source):
    """Подстановки {version}, {n} — те же, что в английском; число элементов списков — как в английском."""
    errs = []
    src = dict(leaves(source))
    for path, text in leaves(content):
        if path in src and sorted(PLACEHOLDER.findall(text)) != sorted(PLACEHOLDER.findall(src[path])):
            errs.append(f"{path}: подстановки {PLACEHOLDER.findall(text)} ≠ английским {PLACEHOLDER.findall(src[path])}")
    return errs


# ---------- Скриншоты ----------

def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path}: не PNG")
    return struct.unpack(">II", head[16:24])


def webp_size(path):
    """Ширина и высота WebP из заголовка: VP8X (с цветовым профилем), VP8L (без потерь) или VP8 (с потерями)."""
    with open(path, "rb") as f:
        head = f.read(30)
    if head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        raise ValueError(f"{path}: не WebP")
    chunk = head[12:16]
    if chunk == b"VP8X":
        return (int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1)
    if chunk == b"VP8L":
        bits = int.from_bytes(head[21:25], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if chunk == b"VP8 ":
        return tuple(int.from_bytes(head[i:i + 2], "little") & 0x3FFF for i in (26, 28))
    raise ValueError(f"{path}: непонятный WebP ({chunk!r})")


def encode_webp(png):
    """WebP рядом с PNG. Без потерь — пиксель в пиксель и раза в три меньше PNG; с потерями (качество 90) берётся,
    только если он хотя бы вдвое меньше: так выходит у кадров с градиентным фоном. Профиль Display P3 сохраняется,
    иначе цвета поплывут."""
    # Временные имена свои у каждого запуска, на место файл встаёт целиком: параллельные сборки не мешают друг другу.
    webp = png.with_suffix(".webp")
    lossless, lossy = (png.with_name(f".{png.stem}.{os.getpid()}.{kind}.webp") for kind in ("lossless", "lossy"))
    try:
        for out, opts in ((lossless, ["-lossless", "-z", "9"]), (lossy, ["-q", "90", "-m", "6", "-sharp_yuv"])):
            r = subprocess.run(["cwebp", "-quiet", "-metadata", "icc", str(png), *opts, "-o", str(out)],
                               capture_output=True, text=True)   # libpng шумит про iCCP — это безвредно
            if r.returncode:
                raise RuntimeError(f"cwebp {png}: {r.stderr.strip()}")
        best = lossy if lossy.stat().st_size * 2 <= lossless.stat().st_size else lossless
        best.replace(webp)
    finally:
        lossless.unlink(missing_ok=True)
        lossy.unlink(missing_ok=True)
    return webp


def update_webp():
    """Перекодирует в WebP скриншоты, у которых копии нет или она старше PNG."""
    stale = [png for code in CODES for png in sorted((ROOT / "assets" / code).glob("*.png"))
             if not png.with_suffix(".webp").exists() or png.with_suffix(".webp").stat().st_mtime < png.stat().st_mtime]
    if not stale:
        return
    if not shutil.which("cwebp"):
        warnings.append(f"нет cwebp (brew install webp) — не обновлено WebP-копий: {len(stale)}")
        return
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as pool:
        list(pool.map(encode_webp, stale))
    print(f"  WebP: обновлено {len(stale)}")


def screenshot(lang, name, alt, errs, where):
    """Пара светлый/тёмный: assets/<язык>/<имя>-<тема>.png; если её нет — английская, затем любая другая
    (с предупреждением при сборке)."""
    for folder in dict.fromkeys([lang, SOURCE, *CODES]):
        files = {t: ROOT / "assets" / folder / f"{name}-{t}.png" for t in THEMES}
        if all(p.exists() for p in files.values()):
            if folder != lang:
                warnings.append(f"{lang}: нет assets/{lang}/{name}-*.png — показываю assets/{folder}/")
            w, h = png_size(files["light"])
            if png_size(files["dark"]) != (w, h):
                errs.append(f"{where}: у assets/{folder}/{name}-light.png и -dark.png разные размеры")
            for p in files.values():
                webp = p.with_suffix(".webp")
                if not webp.exists():
                    errs.append(f"{where}: нет assets/{folder}/{webp.name} — запустите python3 site/build.py")
                elif webp_size(webp) != (w, h):
                    errs.append(f"{where}: assets/{folder}/{webp.name} не совпадает по размеру с PNG — "
                                "удалите его и запустите python3 site/build.py")
            base = f"../assets/{folder}/{name}"
            return {"alt": alt, "light": f"{base}-light.png", "dark": f"{base}-dark.png",
                    "light_webp": f"{base}-light.webp", "dark_webp": f"{base}-dark.webp", "width": w, "height": h}
    errs.append(f"{where}: нет assets/<язык>/{name}-light.png и -dark.png ни для одного языка")
    return {"alt": alt, "light": "", "dark": "", "light_webp": "", "dark_webp": "", "width": 0, "height": 0}


# ---------- Шаблон: {{путь}} — текст (экранируется, \n → <br>), {{{путь}}} — готовый HTML,
#            {{#each путь}}…{{/each}} — цикл ({{.}} — сам элемент), {{#if путь}}…{{else}}…{{/if}} ----------

TOKEN = re.compile(r"\{\{\{\s*([\w.@]+)\s*\}\}\}|\{\{\s*([#/]?)(each|if|else)?\s*([\w.@]*)\s*\}\}")


def parse(src):
    root, stack, pos = [], [], 0
    node = root
    for m in TOKEN.finditer(src):
        node.append(src[pos:m.start()])
        pos = m.end()
        raw, sigil, kw, name = m.groups()
        if raw:
            node.append(("raw", raw))
        elif sigil == "#":
            block = (kw, name, [], [])
            node.append(block)
            stack.append((node, block))
            node = block[2]
        elif kw == "else":
            node = stack[-1][1][3]
        elif sigil == "/":
            node = stack.pop()[0]
        else:
            node.append(("text", name))
    node.append(src[pos:])
    if stack:
        raise SyntaxError("template: незакрытый блок " + stack[-1][1][0])
    return root


def lookup(scopes, name):
    if name == ".":
        return scopes[-1]
    first, *rest = name.lstrip(".").split(".")
    for scope in ([scopes[-1]] if name.startswith(".") else reversed(scopes)):
        if isinstance(scope, dict) and first in scope:
            v = scope[first]
            for part in rest:
                v = v[part]
            return v
    raise KeyError(f"template: нет значения {name!r}")


def text(v):
    return html.escape(str(v)).replace("\n", "<br>")


def render(tree, scopes):
    out = []
    for n in tree:
        if isinstance(n, str):
            out.append(n)
        elif n[0] == "raw":
            out.append(str(lookup(scopes, n[1])))
        elif n[0] == "text":
            out.append(text(lookup(scopes, n[1])))
        elif n[0] == "each":
            for item in lookup(scopes, n[1]):
                out.append(render(n[2], scopes + [item]))
        elif n[0] == "if":
            out.append(render(n[2] if lookup(scopes, n[1]) else n[3], scopes))
    return "".join(out)


# ---------- Сборка ----------

warnings = []


def load_all():
    schema = json.loads((SITE / "content.schema.json").read_text())
    errs, contents = [], {}
    files = {p.name[len("content."):-len(".json")]: p for p in SITE.glob("content.*.json") if p.name != "content.schema.json"}
    for code in files:
        if code not in CODES:
            errs.append(f"content.{code}.json: язык {code!r} не из списка: {', '.join(CODES)}")
    if SOURCE not in files:
        errs.append(f"нет content.{SOURCE}.json — исходного текста")
        return contents, errs
    for code in [c for c in CODES if c in files]:
        name = files[code].name
        try:
            data = json.loads(files[code].read_text())
        except json.JSONDecodeError as e:
            errs.append(f"{name}: не JSON: {e}")
            continue
        e = validate(data, schema, schema)
        if not e and data["lang"] != code:
            e.append(f"$.lang: {data['lang']!r}, а файл — для {code!r}")
        contents[code] = data
        errs += [f"{name}: {x}" for x in e]
    if not errs:
        for code, data in contents.items():
            errs += [f"content.{code}.json: {x}" for x in check_against_source(data, contents[SOURCE])]
    return contents, errs


def download_url():
    """Установочный образ текущей версии — первая версия ленты macos/feed.xml (<swabbie:dmg>, иначе <enclosure>).
    Это единственная ссылка сайта на GitHub (правило 2026-12-07): ни списка релизов, ни «All versions».
    Скрипт страницы подставляет то же самое из ленты; здесь — для тех, у кого скрипт не работает."""
    import xml.etree.ElementTree as ET
    item = ET.parse(ROOT / "macos" / "feed.xml").getroot().find("channel/item")
    if item is None:
        return None
    el = item.find("{https://swabbie.app/xml/feed}dmg")
    el = el if el is not None else item.find("enclosure")
    return el.get("url") if el is not None else None


def price_both(data):
    """Строка с обеими ценами под припиской (F-007): `price_both_usd` — первой доллары (по умолчанию в HTML, как без
    скрипта), `price_both_eur` — первым евро; скрипт страницы выбирает по догадке о месте оплаты. У языка без
    `price_eur` / `price_both` (до переводов) строки нет — показывается только `price`."""
    full = data["pricing"]["full"]
    if not full.get("price_eur") or not full.get("price_both"):
        return {"price_both_usd": "", "price_both_eur": "", "price_eur": ""}
    both = lambda first, second: full["price_both"].replace("{first}", first).replace("{second}", second)
    return {"price_both_usd": both(full["price"], full["price_eur"]), "price_both_eur": both(full["price_eur"], full["price"]),
            "price_eur": full["price_eur"]}


def page_context(code, data, built, errs, path="", flag="page_home"):
    shots = {k: screenshot(code, k, v["alt"], errs, f"content.{code}.json: screenshots.{k}")
             for k, v in data["screenshots"].items()}
    names = {c: (n, loc) for c, n, loc in LANGUAGES}
    langs = [{"code": c, "name": names[c][0], "current": c == code} for c in built]
    alternates = "\n".join(
        f'<link rel="alternate" hreflang="{c}" href="{BASE_URL}{c}/{path}">' for c in built
    ) + f'\n<link rel="alternate" hreflang="x-default" href="{BASE_URL}{path}">'
    root = "../" * (1 + path.count("/"))       # от /<язык>/[страница/] до корня сайта
    # Строки для скрипта страницы: история версий, размер архива, «вышла версия».
    script = {"lang": code, "langs": built, "source": SOURCE, "root": root, **data["script"]}
    title = {"page_thanks": data["thanks"]["meta_title"], "page_activate": data["activate"]["meta_title"],
             "page_privacy": data["privacy"]["meta_title"], "page_terms": data["terms"]["meta_title"]}.get(flag, data["meta"]["title"])
    return {
        **data, "shots": shots, "langs": langs, "current_name": names[code][0],
        "og_locale": names[code][1], "url": f"{BASE_URL}{code}/{path}", "base_url": BASE_URL,
        "alternates": alternates, "root": root, "page_path": path, "page_title": title,
        "home_href": "#top" if flag == "page_home" else f"{root}{code}/", "purchase_url": PURCHASE_URL + PURCHASE_QUERY,
        **price_both(data),
        "download_url": DOWNLOAD_URL,
        **{f: f == flag for _, f in PAGES},
        "script_json": json.dumps(script, ensure_ascii=False).replace("</", "<\\/"),
    }


def redirect_page(built, meta, path=""):
    """Корень сайта: выбор языка — сохранённый на сайте, иначе по языкам браузера, иначе английский.
    meta — тексты исходного языка: по ним мессенджеры строят превью ссылки на swabbie.app."""
    e = html.escape
    up = "../" * path.count("/")               # от /<страница>/ до корня сайта
    links = "\n".join(f'<li><a href="{up}{c}/{path}" hreflang="{c}" lang="{c}">{html.escape(n)}</a></li>'
                      for c, n, _ in LANGUAGES if c in built)
    alternates = "\n".join(f'<link rel="alternate" hreflang="{c}" href="{BASE_URL}{c}/{path}">' for c in built)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Swabbie</title>
<meta name="description" content="{e(meta["description"])}">
<meta name="color-scheme" content="dark light">
<meta property="og:title" content="{e(meta["title"])}">
<meta property="og:description" content="{e(meta["share_description"])}">
<meta property="og:image" content="{BASE_URL}assets/og.jpg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:type" content="website">
<meta property="og:url" content="{BASE_URL}{path}">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" type="image/png" href="{up}assets/favicon.png">
<link rel="apple-touch-icon" href="{up}assets/apple-touch-icon.png">
{alternates}
<link rel="alternate" hreflang="x-default" href="{BASE_URL}{path}">
<script>
(() => {{
  const langs = {json.dumps(built)};
  {PICK_JS}
  let saved = null;
  try {{ saved = localStorage.getItem("swabbie.lang"); }} catch (e) {{}}
  const lang = langs.includes(saved) ? saved : pick(navigator.languages || [navigator.language], langs) || "{SOURCE}";
  location.replace("{up}" + lang + "/{path}" + location.search + location.hash);
}})();
</script>
<noscript><meta http-equiv="refresh" content="0; url={up}{SOURCE}/{path}"></noscript>
<style>body{{font:16px/1.5 -apple-system,system-ui,sans-serif;margin:40px;color:#55556a}}a{{color:inherit}}</style>
</head>
<body>
<ul>
{links}
</ul>
</body>
</html>
"""


# Сопоставление языка браузера с языком сайта; тот же код — в шаблоне (переключатель ставит язык браузера первым).
PICK_JS = """const pick = (prefs, langs) => {
    const has = (c) => langs.includes(c) ? c : null;
    for (const raw of prefs) {
      const t = String(raw).toLowerCase(), base = t.split("-")[0];
      const exact = langs.find((c) => c.toLowerCase() === t);
      if (exact) return exact;
      if (base === "zh") { const c = /hant|-tw|-hk|-mo/.test(t) ? "zh-Hant" : "zh-Hans"; if (has(c)) return c; continue; }
      if (base === "pt") { if (has("pt-BR")) return "pt-BR"; continue; }
      if (base === "no" || base === "nn" || base === "nb") { if (has("nb")) return "nb"; continue; }
      const prefix = langs.find((c) => c.toLowerCase().split("-")[0] === base);
      if (prefix) return prefix;
    }
    return null;
  };"""


def sitemap(built):
    urls = ""
    for path in ("", "activate/", "privacy/", "terms/"):   # thanks/ — страница после оплаты, в поиск не нужна
        alt = "".join(f'\n    <xhtml:link rel="alternate" hreflang="{c}" href="{BASE_URL}{c}/{path}"/>' for c in built)
        urls += "".join(f"\n  <url>\n    <loc>{BASE_URL}{c}/{path}</loc>{alt}\n  </url>" for c in built)
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            f'xmlns:xhtml="http://www.w3.org/1999/xhtml">{urls}\n</urlset>\n')


DOWNLOAD_URL = download_url() or BASE_URL       # без ленты — на главную (такого на сайте не бывает)


def main(argv):
    if argv[:1] == ["langs"]:
        print("\n".join(CODES))
        return 0
    check = "--check" in argv
    if not check:
        update_webp()
    contents, errs = load_all()
    built = [c for c in CODES if c in contents]
    tree = parse((SITE / "template.html").read_text().replace("/*PICK_JS*/", PICK_JS))
    pages = {}
    if not errs:
        for code in built:
            for path, flag in PAGES:
                ctx = page_context(code, contents[code], built, errs, path, flag)
                try:
                    pages[code + "/" + path] = render(tree, [ctx])
                except KeyError as e:
                    errs.append(f"content.{code}.json: {e.args[0]}")
    for w in dict.fromkeys(warnings):
        print(f"  ! {w}", file=sys.stderr)
    if errs:
        print("Сайт не собран:", *errs, sep="\n  ✗ ", file=sys.stderr)
        return 1
    missing = [c for c in CODES if c not in contents]
    if missing:
        print(f"  ! страниц ещё нет: {' '.join(missing)}", file=sys.stderr)
    if check:
        print(f"  сайт: тексты в порядке ({len(built)} из {len(CODES)} языков)")
        return 0
    for where, page in pages.items():
        (ROOT / where).mkdir(parents=True, exist_ok=True)
        (ROOT / where / "index.html").write_text(page)
    for path, _ in PAGES:
        (ROOT / path).mkdir(parents=True, exist_ok=True)
        (ROOT / path / "index.html").write_text(redirect_page(built, contents[SOURCE]["meta"], path))
    (ROOT / "sitemap.xml").write_text(sitemap(built))
    print(f"  сайт собран: {' '.join(built)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
