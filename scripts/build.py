"""Generate README.md, index.json and the site from packages/ and data/.

    python scripts/build.py                 README.md and index.json
    python scripts/build.py --site _site    also the site
"""

import argparse
import datetime
import html
import json
import pathlib
import re
import shutil
import sys
import tomllib
import urllib.parse

import jsonschema

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from entries import ROOT, load_entries  # noqa: E402

OWNER = "safdafang"
SOURCE = f"https://github.com/{OWNER}/goose-index"
SITE = f"https://{OWNER}.github.io/goose-index/"
UPSTREAM = "https://github.com/aardappel/goose"
INDEX_VERSION = 1

KINDS = {  # order is the listing order inside a category
    "package": ("Package", "Packages"),
    "binding": ("Binding", "Bindings"),
    "tool": ("Tool", "Tools"),
    "editor": ("Editor", "Editors"),
    "app": ("App", "Apps"),
    "fork": ("Fork", "Forks"),
    "learning-resource": ("Learning", "Learning"),
}
OSES = {"linux": "Linux", "macos": "macOS", "windows": "Windows"}
STATUS = {  # label, symbol, sentence
    "pass": ("builds", "✓", "builds and links with the latest Goose release"),
    "check": ("checks only", "◐", "typechecks, but the native build failed"),
    "fail": ("fails", "✕", "could not be fetched, resolved or typechecked"),
    "skip": ("not built", "–", "not built"),
}
esc = html.escape


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def load():
    with (ROOT / "schema" / "categories.toml").open("rb") as f:
        cats = tomllib.load(f)["category"]
    meta_doc = read_json(ROOT / "data" / "meta.json") or {"entries": {}}
    compat_doc = read_json(ROOT / "data" / "compat.json")
    history_doc = read_json(ROOT / "data" / "history.json")
    tags_doc = read_json(ROOT / "data" / "tags.json") or {"entries": {}}
    swh_doc = read_json(ROOT / "data" / "swh.json") or {"entries": {}}
    entries = []
    for id_, (_, e) in load_entries().items():
        entries.append(model(e, meta_doc["entries"].get(id_), (compat_doc or {}).get("results", {}).get(id_)))
    order = {c["id"]: i for i, c in enumerate(cats)}
    kord = list(KINDS)
    entries.sort(key=lambda x: (order[x["category"]], kord.index(x["kind"]), x["name"].lower()))
    for c in cats:
        c["count"] = sum(1 for x in entries if x["category"] == c["id"])
    return cats, entries, meta_doc, compat_doc, history_doc, tags_doc, swh_doc


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def model(e, m, compat):
    """Merge an entry file with its fetched facts."""
    m = m or {}
    repo = m.get("canonical_repo") or e.get("repo")  # where a renamed repository lives now
    x = {
        "id": e["id"], "name": e["name"], "kind": e["kind"], "category": e["category"],
        "tags": e["tags"], "description": e["description"],
        "repo": repo, "url": e.get("url") or repo,
        "page": f"{SITE}p/{e['id']}/",
        "available": m.get("exists", True) if e.get("repo") else True,
        "archived": bool(m.get("archived")),
        "latest_tag": m.get("latest_tag"), "tag_count": m.get("tag_count"),
        "default_branch": m.get("default_branch"), "last_commit": m.get("last_commit"),
        "created": m.get("created"), "stars": m.get("stars"),
        "license": e.get("license_override") or m.get("license"),
        "license_source": "entry" if e.get("license_override") else ("github" if m else None),
        "platforms": e["platforms"],
        "native": {"c": e["native"]["c"], "cmake": e["native"]["cmake"],
                   "system_libs": {o: (e["native"].get("system_libs") or {}).get(o, []) for o in OSES},
                   "tools": e["native"].get("tools", [])},
        "upstream_fork": e.get("upstream_fork"),
        "compat": None, "requires": [],
    }
    if e.get("import"):
        imp = e["import"]
        ref = x["latest_tag"] or x["default_branch"] or "main"
        source = imp.get("path") or (repo or "").removeprefix("https://")
        usable = x["available"] and not imp.get("subdir")  # no line to paste for a repository that is gone
        x["import"] = {
            "name": imp["name"], "source": source, "ref": ref, "pinned": bool(x["latest_tag"]),
            "commit": m.get("latest_tag_commit") if x["latest_tag"] else None,
            "line": f'import {imp["name"]} from "{source}@{ref}";' if usable else None,
            "modules": imp.get("modules", []), "subdir": imp.get("subdir"),
        }
    else:
        x["import"] = None
    if compat:
        x["compat"] = {o: slim(compat.get(o)) for o in OSES if compat.get(o)}
        reqs = {}
        for r in compat.values():
            for q in r.get("requires", []):
                reqs[q["name"]] = q["source"]
        x["requires"] = [{"name": n, "source": s} for n, s in sorted(reqs.items())]
    return x


def slim(r):
    keep = ("status", "ref", "stage", "detail", "reason", "entry", "goose", "ran_at")
    return {k: r[k] for k in keep if r.get(k)}


def compat_status(x, o):
    return ((x["compat"] or {}).get(o) or {}).get("status")


def older(r, goose):
    """The Goose release a result was made with, when it is not the one the last run tested."""
    g = (r or {}).get("goose")
    return g if g and goose and g != goose and r.get("status") != "skip" else None


def ago(iso, ref):
    if not iso:
        return ""
    d = (ref - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))).days
    if d < 1:
        return "today"
    if d < 2:
        return "yesterday"
    if d < 45:
        return f"{d} days ago"
    if d < 540:
        return f"{round(d / 30)} months ago"
    return f"{d / 365:.1f} years ago"


def write_index(cats, entries, meta_doc, compat_doc, at):
    doc = {
        "$schema": f"{SITE}schema/index.schema.json",
        "format": "goose-index",
        "version": INDEX_VERSION,
        "generated_at": at,
        "meta_fetched_at": meta_doc.get("fetched_at"),
        "compat": ({"goose": compat_doc.get("goose"), "ran_at": compat_doc.get("ran_at"),
                    "run_url": compat_doc.get("run_url")} if compat_doc else None),
        "site": SITE, "source": SOURCE,
        "categories": [{"id": c["id"], "title": c["title"], "scope": c["scope"], "count": c["count"]} for c in cats],
        "entries": entries,
    }
    schema = json.loads((ROOT / "schema" / "index.schema.json").read_text(encoding="utf-8"))
    errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}"
              for e in jsonschema.Draft202012Validator(schema).iter_errors(doc)]
    if errors:
        sys.exit("index.json does not match schema/index.schema.json:\n  " + "\n  ".join(errors[:20]))
    text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
    (ROOT / "index.json").write_text(text, encoding="utf-8", newline="\n")
    return text


def md_escape(s):
    return s.replace("|", "\\|").replace("<", "&lt;")


def anchor(title):
    return re.sub(r"[^a-z0-9 -]", "", title.lower()).replace(" ", "-")


def shield(text):
    """Escape text for a static shields.io badge path."""
    return urllib.parse.quote(text.replace("-", "--").replace("_", "__"), safe="")


def readme_icon(name, alt, title=None):
    t = f' title="{esc(title)}"' if title else ""
    return f'<img src=".github/assets/icons/{name}.svg" width="15" height="15" alt="{esc(alt)}"{t}>'


def write_readme(cats, entries, compat_doc, at, ref_time):
    n = len(entries)
    by_kind = {k: sum(1 for x in entries if x["kind"] == k) for k in KINDS}
    ic = readme_icon
    out = [
        "<!-- Generated by scripts/build.py from packages/ and data/. Do not edit this file:",
        "     change packages/<id>.toml and the bot regenerates it. -->",
        "",
        f'<p align="center"><a href="{SITE}"><img src=".github/assets/banner.png" '
        'alt="Goose Package Index" width="100%"></a></p>',
        "",
        '<p align="center">',
        *(f'  <a href="{SOURCE}/actions/workflows/{w}.yml"><img alt="{w}" '
          f'src="{SOURCE}/actions/workflows/{w}.yml/badge.svg"></a>' for w in ("update", "compat")),
        f'  <a href="#contents"><img alt="{n} entries" src="https://img.shields.io/badge/entries-{n}-5E8C61"></a>',
        *([f'  <a href="{SITE}compat/"><img alt="tested against Goose {compat_doc["goose"]}" '
           f'src="https://img.shields.io/badge/goose-{shield(compat_doc["goose"])}-F28C28"></a>'] if compat_doc else []),
        '  <a href="#licence"><img alt="Licence: MIT and CC0" '
        'src="https://img.shields.io/badge/licence-MIT%20%2B%20CC0-blue"></a>',
        "</p>",
        "",
        f'<p align="center"><b><a href="{SITE}">Search the index</a></b> · '
        f'<a href="{SITE}compat/">Compatibility matrix</a> · '
        f'<a href="{SITE}stats/">Stats</a> · '
        f'<a href="{SITE}index.json"><code>index.json</code></a> · '
        f'<a href="{SITE}llms.txt"><code>llms.txt</code></a> · '
        f'<a href="{SITE}feed.xml">RSS</a> · '
        '<a href="CONTRIBUTING.md">Add a project</a></p>',
        "",
        f"Libraries, tools, editor plugins, programs and guides for the [Goose programming language]({UPSTREAM}), "
        "found by searching all of GitHub, read by hand, described in our own words and build-tested "
        "against the latest Goose release on Linux, macOS and Windows.",
        "",
        "> [!NOTE]",
        "> **An index, not a registry.** Every entry is a link to its author's own git repository. "
        "Nothing is hosted, mirrored or vendored here. To use a package, paste its `import` line: "
        "Goose fetches it from the source.",
        "",
        "| " + " | ".join(KINDS[k][1] for k in KINDS if by_kind[k]) + " | **Total** |",
        "|" + "--:|" * (sum(1 for k in KINDS if by_kind[k]) + 1),
        "| " + " | ".join(str(by_kind[k]) for k in KINDS if by_kind[k]) + f" | **{n}** |",
        "",
        "## Legend",
        "",
        "| Mark | Meaning |",
        "|---|---|",
        f"| {ic('star', 'stars')} | stars on the source repository |",
        f"| {ic('tag', 'tag')} | latest tag; untagged entries pin a branch, which moves |",
        f"| {ic('warn', 'no license')} | no license file: nobody may reuse the code until the author adds one |",
        f"| {ic('archived', 'archived')} | archived by its author |",
        *(["| " + " ".join(ic(s, STATUS[s][0]) for s in ("pass", "check", "fail"))
           + " | build status against Goose " + md_escape(compat_doc["goose"]) + ", one mark each for Linux, "
           f"macOS and Windows: {ic('pass', 'builds')} builds, {ic('check', 'checks only')} typechecks only, "
           f"{ic('fail', 'fails')} fails, {ic('skip', 'not tested')} not tested, "
           f"{ic('stale', 'earlier release')} after a mark: that result is from an earlier Goose release |"]
          if compat_doc
          else ["| " + " ".join(ic(s, STATUS[s][0]) for s in ("pass", "check", "fail"))
                + " | build status: not tested yet |"]),
        "",
        "## Contents",
        "",
    ]
    for c in cats:
        if c["count"]:
            out.append(f"- [{c['title']}](#{anchor(c['title'])}) ({c['count']})")
    for c in cats:
        if not c["count"]:
            continue
        out += ["", f"## {c['title']}", "", f"_{c['scope']}_", ""]
        for x in entries:
            if x["category"] != c["id"]:
                continue
            bits = [f"- **[{md_escape(x['name'])}]({x['url']})**"]
            if x["kind"] not in ("package", "app"):
                bits.append(f"_{KINDS[x['kind']][0].lower()}_")
            line = " ".join(bits) + " — " + md_escape(x["description"])
            facts = []
            if not x["available"]:
                facts.append("**repository unavailable**")
            if x["archived"]:
                facts.append(f"{ic('archived', 'archived')} archived")
            if x["stars"]:
                facts.append(f"{ic('star', 'stars')} {x['stars']}")
            if x["latest_tag"]:
                facts.append(f"{ic('tag', 'tag')} {md_escape(x['latest_tag'])}")
            if x["license"] == "none":
                facts.append(f"{ic('warn', 'no license')} no license")
            goose = (compat_doc or {}).get("goose")
            st = []
            for o, label in OSES.items():
                r = (x["compat"] or {}).get(o)
                s = (r or {}).get("status")
                if s in ("pass", "check", "fail"):
                    old = older(r, goose)
                    mark = ic(s, f"{label}: {STATUS[s][0]}", f"{label}: {STATUS[s][0]}")
                    if old:
                        mark += ic("stale", f"tested with Goose {old}", f"tested with Goose {old}")
                    st.append(mark)
                else:
                    st.append("")
            if any(st):
                facts.append(" ".join(m or ic("skip", f"{label}: not tested", f"{label}: not tested")
                                      for m, label in zip(st, OSES.values())))
            if facts:
                line += " " + " · ".join(facts)
            out.append(line)
            if x["import"] and x["import"]["line"]:
                out.append(f"  `{x['import']['line']}`")
    out += [
        "",
        "## How the index works",
        "",
        "- **How entries were found.** Repository, code and topic search across GitHub, every fork of "
        "`aardappel/goose`, the upstream issues, pull requests and discussions, and the links in the "
        "READMEs of verified Goose projects. Each candidate was kept or dropped by reading its files: "
        "projects that merely share the name (the `pressly/goose` migration tool, the `block/goose` "
        "agent and others) are excluded. The full record, with a reason for every decision, is in "
        "[`discovery/candidates.csv`](discovery/candidates.csv). A weekly scout repeats the search for what "
        "is new, adds confident finds that pass validation, and opens an issue for doubtful ones.",
        "- **What updates by itself.** Tags, stars, last commit, archived state and license are fetched "
        "daily; build status is tested weekly. Edits to existing descriptions, categories and native "
        "requirements happen by pull request.",
        f"- **Data for tools.** [`index.json`](index.json) (also at {SITE}index.json) holds every entry "
        "with its import line, native requirements and build results. Its format is documented in "
        f"[docs/index-json.md](docs/index-json.md) and versioned. For AI agents, [`llms.txt`]({SITE}llms.txt) "
        f"and [`llms-full.txt`]({SITE}llms-full.txt) provide plain-text summaries of the catalog; Atom feeds "
        f"list new projects ([`feed.xml`]({SITE}feed.xml)) and tagged releases ([`releases.xml`]({SITE}releases.xml)).",
        "",
        "## Contributing",
        "",
        "Adding a project is one file, `packages/<id>.toml`, in a pull request: see "
        "[CONTRIBUTING.md](CONTRIBUTING.md). Wrong description, dead link, or you are the author and want "
        f"your project removed? [Open an issue]({SOURCE}/issues/new/choose). Everyone taking part follows the "
        "[code of conduct](CODE_OF_CONDUCT.md); a listed project that looks malicious is reported as described "
        "in [SECURITY.md](SECURITY.md).",
        "",
        "## Licence",
        "",
        "The code here (`scripts/`, `web/`, `.github/`) is [MIT](LICENSE); the entry data and descriptions "
        "(`packages/`, `data/`, this README and `index.json`) are [CC0 1.0](LICENSE). Listed projects keep "
        "their own licenses. Goose is a project of its own authors; this index is not affiliated with it.",
        "",
        f"<sub>Generated {at}.</sub>",
        "",
    ]
    (ROOT / "README.md").write_text("\n".join(out), encoding="utf-8", newline="\n")


ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#8DB580"/>'
        '<path d="M32 56L19.8 37.6L8 18.2Q6.6 11 13.8 12.8L24.8 23.4L27.1 6.4Q32 0 36.9 6.4L39.2 23.4L50.2 12.8Q57.4 11 '
        '56 18.2L44.2 37.6Z" fill="#F28C28" stroke="#F28C28" stroke-width="4" stroke-linejoin="round" '
        'transform="translate(32 33) scale(.82) translate(-32 -30)"/></svg>')
CONTRIBUTE = f"{SOURCE}/blob/main/CONTRIBUTING.md"
PER_PAGE = 18


def art(root, name, cls="i", label=""):
    """An image from the sprite. Decorative unless it gets a label."""
    a11y = f'role="img" aria-label="{esc(label)}"' if label else 'aria-hidden="true" focusable="false"'
    title = f"<title>{esc(label)}</title>" if label else ""
    return f'<svg class="{cls}" {a11y}>{title}<use href="{root}assets/img/sprite.svg#{name}"/></svg>'


def packet(root, kind, cls="packet"):
    return art(root, f"k-{kind}", cls, KINDS[kind][0])


def owner(x):
    u = x["repo"] or x["url"] or ""
    parts = u.removeprefix("https://").removeprefix("http://").split("/")
    if parts[0] in ("github.com", "gitlab.com", "codeberg.org", "git.sr.ht") and len(parts) > 1:
        return parts[1]
    return parts[0]


def author_of(x):
    """(slug, display_name, profile_url) for a repository entry, or None for standalone links."""
    u = x.get("repo") or ""
    parts = u.removeprefix("https://").split("/")
    if len(parts) < 2 or parts[0] not in ("github.com", "gitlab.com", "codeberg.org", "git.sr.ht"):
        return None
    name = parts[1]
    slug = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-")
    return slug, name, f"https://{parts[0]}/{name}"


def build_dep_graph(entries):
    """Return (resolve_fn, used_by_map) linking compat requires to indexed entries."""
    by_src = {}
    for e in entries:
        by_src[e["id"]] = e
        if e.get("repo"):
            r = e["repo"].removeprefix("https://").lower()
            by_src[r] = e
            if r.startswith("github.com/"):
                by_src[r.removeprefix("github.com/")] = e
        if e.get("import") and e["import"].get("source"):
            s = e["import"]["source"].lower()
            by_src[s] = e
            if s.startswith("github.com/"):
                by_src[s.removeprefix("github.com/")] = e

    def resolve(source):
        src = (source or "").rsplit("@", 1)[0].strip().lower()
        if not src:
            return None
        short = src.removeprefix("github.com/")
        slug = re.sub(r"[^a-z0-9]+", "-", short).strip("-")
        return by_src.get(src) or by_src.get(short) or by_src.get(slug)

    used_by = {}
    for e in entries:
        seen = set()
        for q in e.get("requires", []):
            hit = resolve(q.get("source"))
            if hit and hit["id"] != e["id"] and hit["id"] not in seen:
                seen.add(hit["id"])
                used_by.setdefault(hit["id"], []).append(e)
    for deps in used_by.values():
        deps.sort(key=lambda d: (-(d["stars"] or 0), d["name"].lower()))
    return resolve, used_by


def collect_authors(entries):
    """Group repository entries by author slug, sorted by entry count then stars."""
    groups = {}
    kord = list(KINDS)
    for x in entries:
        info = author_of(x)
        if not info:
            continue
        slug, name, url = info
        g = groups.setdefault(slug, {"slug": slug, "name": name, "url": url, "entries": []})
        g["entries"].append(x)
    out = []
    for g in groups.values():
        g["entries"].sort(key=lambda x: (kord.index(x["kind"]), -(x["stars"] or 0), x["name"].lower()))
        g["stars"] = sum(x["stars"] or 0 for x in g["entries"])
        out.append(g)
    out.sort(key=lambda g: (-len(g["entries"]), -g["stars"], g["slug"]))
    return out


SITE_NAME = "Goose Package Index"
SITE_DESC = "An index of libraries, tools and programs for the Goose programming language."
SOCIAL = (".github/assets/social.png", 1280, 640)  # the link preview image, copied to assets/
GOOSE_LANG = {"@type": "ComputerLanguage", "name": "Goose", "url": UPSTREAM}


def json_ld(doc):
    # "</" inside a string would end the script element early
    return ('\n<script type="application/ld+json">'
            + json.dumps(doc, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/") + "</script>")


def crumbs_ld(trail):
    """schema.org breadcrumbs from [(name, site-relative path)]."""
    return {"@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": SITE + p} for i, (n, p) in enumerate(trail, 1)]}


def seo_head(title, desc, path, ld):
    """Canonical address, link previews and structured data. path None: a page not to index."""
    if path is None:
        return '\n<meta name="robots" content="noindex">'
    url = SITE + path
    img, w, h = SOCIAL
    tags = [
        f'<link rel="canonical" href="{esc(url)}">',
        '<meta property="og:type" content="website">',
        f'<meta property="og:site_name" content="{SITE_NAME}">',
        f'<meta property="og:title" content="{esc(title or SITE_NAME)}">',
        f'<meta property="og:description" content="{esc(desc)}">',
        f'<meta property="og:url" content="{esc(url)}">',
        f'<meta property="og:image" content="{SITE}assets/{img.rsplit("/", 1)[-1]}">',
        f'<meta property="og:image:width" content="{w}">',
        f'<meta property="og:image:height" content="{h}">',
        f'<meta property="og:image:alt" content="{SITE_NAME}">',
        '<meta name="twitter:card" content="summary_large_image">',
    ]
    return "\n" + "\n".join(tags) + (json_ld({"@context": "https://schema.org", "@graph": ld}) if ld else "")


def page(root, title, body, desc="", active=None, cls="", head="", path=None, ld=None):
    nav = [("", "Index"), ("compat/", "Compatibility"), ("stats/", "Stats"), ("about/", "About")]
    links = "".join(f'<a href="{root}{h}"{" aria-current=page" if active == h else ""}>{t}</a>' for h, t in nav)
    links += f'<a href="{CONTRIBUTE}">Add a project</a>'
    full = SITE_NAME if not title else f"{title} · {SITE_NAME}"
    desc = desc or SITE_DESC
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(full)}</title>
<meta name="description" content="{esc(desc)}">{seo_head(title, desc, path, ld)}
<meta name="theme-color" content="#8DB580">
<link rel="icon" href="{root}assets/icon.svg" type="image/svg+xml">
<link rel="alternate" type="text/plain" href="{root}llms.txt" title="LLM summary">
<link rel="alternate" type="application/atom+xml" href="{root}feed.xml" title="{SITE_NAME}: New projects">
<link rel="alternate" type="application/atom+xml" href="{root}releases.xml" title="{SITE_NAME}: Tagged releases">
<link rel="preload" href="{root}assets/fonts/nunito.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="{root}assets/style.css">{head}
</head>
<body class="{cls}">
<svg class="defs" aria-hidden="true" focusable="false" width="0" height="0">
<filter id="torn" x="-4%" y="-4%" width="108%" height="108%"><feTurbulence type="fractalNoise" baseFrequency="0.055" numOctaves="4" seed="7"/><feDisplacementMap in="SourceGraphic" scale="9"/></filter>
<filter id="wobble" x="-4%" y="-6%" width="108%" height="112%"><feTurbulence type="fractalNoise" baseFrequency="0.011 0.03" numOctaves="2" seed="3"/><feDisplacementMap in="SourceGraphic" scale="7"/></filter>
<filter id="leafy" x="-6%" y="-6%" width="112%" height="112%"><feTurbulence type="fractalNoise" baseFrequency="0.028" numOctaves="3" seed="11"/><feDisplacementMap in="SourceGraphic" scale="30"/></filter>
</svg>
<a class="skip" href="#main">Skip to content</a>
<header class="top"><div class="wrap top-in">
<a class="plank brand" href="{root}">{art(root, "foot", "logo")}<span>Goose-index</span></a>
<nav class="plank nav" aria-label="Site">{links}</nav>
<a class="plank gh" href="{SOURCE}" aria-label="The index on GitHub" title="The index on GitHub">{art(root, "i-github", "i")}</a>
</div></header>
<main class="wrap" id="main">
{body}
</main>
<footer class="wrap foot"><div class="foot-in paper">
<p>An index of links: every project lives in its author's repository, and nothing is hosted or mirrored here.
Data is regenerated daily from <a href="{SOURCE}/tree/main/packages">packages/</a>:
<a href="{root}index.json">index.json</a>, <a href="{root}llms.txt">llms.txt</a>,
<a href="{root}feed.xml">RSS</a>. Not affiliated with the Goose project.</p>
</div></footer>
<script src="{root}assets/app.js" defer></script>
</body>
</html>
"""


def compat_badges(x, compact=False, goose=None):
    if not x["compat"]:
        return ""
    out = []
    for o, label in OSES.items():
        r = x["compat"].get(o)
        s = (r or {}).get("status")
        if not s:
            continue
        lab, sym, sentence = STATUS[s]
        tip = f"{label}: {sentence}" + (f" ({r.get('reason')})" if s == "skip" and r.get("reason") else "")
        old = older(r, goose)
        if old:
            tip += f". Last tested with Goose {old}"
        text = label[0] if compact else label
        out.append(f'<span class="os s-{s}{" old" if old else ""}" title="{esc(tip)}">{sym} {text}</span>')
    if all("s-skip" in b for b in out):
        return ""
    return '<span class="oses">' + "".join(out) + "</span>"


def license_html(x):
    if x["license"] == "none":
        return '<span class="flag" title="No license file: the code may not be reused until the author adds one">no license</span>'
    if x["license"] == "other":
        return '<span title="A license GitHub cannot name; see the repository">custom license</span>'
    return f"<span>{esc(x['license'])}</span>" if x["license"] else ""


def code_html(line):
    m = re.fullmatch(r'import (\S+) from "(.*)";', line)
    if not m:
        return esc(line)
    return (f'<span class="kw">import</span> {esc(m[1])} <span class="kw">from</span> '
            f'<span class="str">"{esc(m[2])}"</span>;')


def import_block(root, x, big=False):
    imp = x["import"]
    if not imp:
        return ""
    if not x["available"]:
        return '<div class="import note">The repository is unavailable, so there is nothing to import.</div>'
    if not imp["line"]:
        return (f'<div class="import note">Lives in <code>{esc(imp["subdir"])}/</code> of its repository, which Goose '
                f'cannot import by URL yet: copy that folder next to your program and '
                f'<code>import {esc(imp["name"])} from "./{esc(imp["subdir"].rsplit("/", 1)[-1])}";</code></div>')
    warn = "" if imp["pinned"] else ('<p class="unpinned">No tags yet, so this pins a branch: builds can change under you.</p>')
    return (f'<div class="code{" big" if big else ""}"><code>{code_html(imp["line"])}</code>'
            f'<button type="button" class="copy" data-copy="{esc(imp["line"])}">{art(root, "i-clip")}<span>Copy</span></button></div>{warn}')


def card(x, root, cats_by_id, ref_time, goose=None, off=False):
    text = " ".join([x["name"], x["id"], x["description"], " ".join(x["tags"]), x["kind"], owner(x),
                     cats_by_id[x["category"]]["title"], (x["import"] or {}).get("name") or ""]).lower()
    data = {
        "id": x["id"], "kind": x["kind"], "cat": x["category"], "text": text, "name": x["name"].lower(),
        "stars": x["stars"] or 0, "updated": x["last_commit"] or "", "tagged": int(bool(x["latest_tag"])),
        "licensed": int(x["license"] not in ("none", None)),
        **{f"c-{o}": compat_status(x, o) or "" for o in OSES},
        "claims": " ".join(x["platforms"]),
    }
    attrs = " ".join(f'data-{k}="{esc(str(v))}"' for k, v in data.items())
    facts = []
    if not x["available"]:
        facts.append('<span class="flag">repository unavailable</span>')
    if x["archived"]:
        facts.append('<span class="flag soft">archived</span>')
    if x["repo"]:
        facts.append(f'<span title="GitHub stars">{art(root, "i-star", "i star")}{x["stars"] or 0}</span>')
    if x["last_commit"]:
        facts.append(f'<span title="Last commit {esc(x["last_commit"][:10])}">{art(root, "i-calendar", "i")}{ago(x["last_commit"], ref_time)}</span>')
    if x["latest_tag"]:
        facts.append(f'<span class="tag" title="Latest tag">{art(root, "i-tag", "i")}{esc(x["latest_tag"])}</span>')
    if x["license"] == "none":
        facts.append(license_html(x))
    tags = "".join(f'<span class="sprout">{esc(t)}</span>' for t in x["tags"][:2])
    copy = ""
    if x["import"] and x["import"]["line"]:
        copy = (f'<button type="button" class="copy pinbtn" data-copy="{esc(x["import"]["line"])}" '
                f'title="Copy: {esc(x["import"]["line"])}">{art(root, "i-clip")}<span class="sr">Copy the import line</span></button>')
    cat = cats_by_id[x["category"]]
    au = author_of(x)
    by_html = (f'<a href="{root}u/{au[0]}/">{esc(au[1])}</a>' if au else esc(owner(x)))
    return f"""<li class="card{' off' if off else ''}" {attrs}>
<a class="card-pic" href="{root}p/{x['id']}/" tabindex="-1">{packet(root, x['kind'])}</a>
<div class="card-body">
<a class="card-title" href="{root}p/{x['id']}/">{esc(x['name'])}</a>
<span class="by">by {by_html} · <a href="{root}c/{cat['id']}/" title="{esc(cat['title'])}">{KINDS[x['kind']][0].lower()}</a></span>
<p class="desc">{esc(x['description'])}</p>
{f'<div class="sprouts">{tags}</div>' if tags else ''}
<div class="facts">{''.join(facts)}{compat_badges(x, compact=True, goose=goose)}</div>
</div>{copy}
</li>"""


def mini(x, root):
    tags = "".join(f'<span class="sprout">{esc(t)}</span>' for t in x["tags"][:2])
    stars = f'<span class="stars">{art(root, "i-star", "i star")}{x["stars"] or 0}</span>' if x["repo"] else ""
    return (f'<li class="mini"><a class="mini-pic" href="{root}p/{x["id"]}/" tabindex="-1">{packet(root, x["kind"])}</a>'
            f'<div><a class="card-title" href="{root}p/{x["id"]}/">{esc(x["name"])}</a>'
            f'<p class="desc">{esc(x["description"])}</p><div class="mini-foot"><span class="sprouts">{tags}</span>{stars}</div></div></li>')


def empty_state(root):
    return f"""<div class="empty" id="empty" hidden>
<p class="empty-sign plank"><span id="empty-what">No entries found</span></p>
<p class="empty-hint">Try another word, or add the project you were looking for.</p>
<a class="btn" href="{CONTRIBUTE}">Add a project {art(root, "foot", "i")}</a>
</div>"""


def radio(name, value, text, count=None, checked=False):
    n = f'<span class="n">{count}</span>' if count is not None else ""
    return (f'<label class="opt"><input type="radio" name="{name}" value="{value}"{" checked" if checked else ""}>'
            f'<span class="box"></span><span class="t">{text}</span>{n}</label>')


def home(cats, entries, ref_time, compat_doc):
    root = ""
    cats_by_id = {c["id"]: c for c in cats}
    authors = len({owner(x) for x in entries if x["repo"]})
    kinds = radio("kind", "", "Anything", len(entries), True) + "".join(
        radio("kind", k, v[1], sum(1 for x in entries if x["kind"] == k)) for k, v in KINDS.items())
    catr = radio("cat", "", "Every category", len(entries), True) + "".join(
        radio("cat", c["id"], esc(c["title"]), c["count"]) for c in cats if c["count"])
    sorts = "".join(radio("sort", v, t, checked=(v == "relevance")) for v, t in
                    (("relevance", "Best match"), ("updated", "Recently updated"), ("created", "Newest"), ("stars", "Stars"), ("name", "Name")))
    tested = f"whether it builds with Goose {esc(compat_doc['goose'])}" if compat_doc else "build tests run weekly"
    fresh = sorted((x for x in entries if x["created"] and x["available"]), key=lambda x: x["created"], reverse=True)[:3]
    body = f"""<section class="hero">
<div class="hero-text">
<h1><span class="strip">Every Goose project.</span><br><span class="strip">Stolen into one place.</span></h1>
<p class="sub"><span class="strip">The community index of projects written in Goose.</span></p>
<form class="sign" role="search" action="./#index"><span class="post l"></span><span class="post r"></span>
<label class="sr" for="q">Search the index</label>
<input id="q" name="q" type="search" placeholder="Search packages…" autocomplete="off">
<button type="submit" class="sign-go" aria-label="Search">{art(root, "i-search")}</button>
</form>
<p class="hint paper">Each entry links to its author's repository, with the import line to paste and {tested}. Press <kbd>/</kbd> to search.</p>
</div>
</section>
<div class="planters">
<div class="planter"><div class="planter-box"><p class="planter-label plank">{art(root, "i-box")}{len(entries)} entries</p></div></div>
<div class="planter"><div class="planter-box"><a class="planter-label plank" href="{root}u/">{art(root, "i-people")}{authors} authors</a></div></div>
<div class="planter"><div class="planter-box"><p class="planter-label plank">{art(root, "i-clock")}Updated daily</p></div></div>
</div>
<section class="paper panel fresh" id="fresh"><h2 class="rule">Freshly planted</h2>
<ul class="minis">{''.join(mini(x, root) for x in fresh)}</ul></section>
<section class="yard" id="index" aria-label="All entries">
<aside class="note paper filters">
<div class="filter-head"><h2 class="hand">Filter</h2><button type="button" class="reset-btn" id="reset" hidden>Reset</button></div>
<p class="hand count" id="count" aria-live="polite">{len(entries)} entries</p>
<fieldset><legend class="hand">Kind:</legend>{kinds}</fieldset>
<fieldset><legend class="hand">Sort by:</legend>{sorts}</fieldset>
<fieldset><legend class="hand">Builds on:</legend>
<select id="os" aria-label="Builds on"><option value="">any OS</option><option value="linux">Linux</option><option value="macos">macOS</option><option value="windows">Windows</option></select></fieldset>
<fieldset><legend class="hand">Only:</legend>
<label class="opt"><input type="checkbox" id="importable"><span class="box"></span><span class="t">importable only</span></label>
<label class="opt"><input type="checkbox" id="pure"><span class="box"></span><span class="t">pure Goose</span></label>
<label class="opt"><input type="checkbox" id="tagged"><span class="box"></span><span class="t">tagged releases</span></label>
<label class="opt"><input type="checkbox" id="licensed"><span class="box"></span><span class="t">has a license</span></label>
<label class="opt"><input type="checkbox" id="avail"><span class="box"></span><span class="t">hide unavailable</span></label></fieldset>
<details class="cats"><summary class="hand">Category:</summary><fieldset>{catr}</fieldset></details>
</aside>
<div class="board-wrap">
<div class="board"><ol class="cards" id="cards" data-per-page="{PER_PAGE}" data-total="{len(entries)}">
{''.join(card(x, root, cats_by_id, ref_time, (compat_doc or {}).get("goose")) for x in entries[:PER_PAGE])}
</ol>{empty_state(root)}
<noscript><p class="noscript-note">Showing the first {PER_PAGE} of {len(entries)} entries. Enable JavaScript to search and filter, or browse the <a href="{SOURCE}#contents">full list on GitHub</a>.</p></noscript></div>
<nav class="stones" id="pager" aria-label="Pages" hidden></nav>
</div>
</section>"""
    ld = [{"@type": "WebSite", "name": SITE_NAME, "url": SITE, "description": SITE_DESC, "inLanguage": "en",
           "about": GOOSE_LANG}]
    return page(root, "", body, active="", cls="home", path="", ld=ld)


def category_page(c, cats, entries, ref_time, compat_doc):
    root = "../../"
    cats_by_id = {k["id"]: k for k in cats}
    items = [x for x in entries if x["category"] == c["id"]]
    body = f"""<p class="crumbs"><span class="strip"><a href="{root}">All entries</a> / {esc(c['title'])}</span></p>
<h1><span class="strip">{esc(c['title'])}</span></h1>
<p class="sub"><span class="strip">{esc(c['scope'])} {len(items)} {'entry' if len(items) == 1 else 'entries'}.</span></p>
<div class="board-wrap solo">
<div class="board"><ol class="cards">{''.join(card(x, root, cats_by_id, ref_time, (compat_doc or {}).get("goose")) for x in items)}</ol></div></div>"""
    path = f"c/{c['id']}/"
    ld = [{"@type": "CollectionPage", "name": c["title"], "description": c["scope"], "url": SITE + path,
           "isPartOf": {"@type": "WebSite", "name": SITE_NAME, "url": SITE}},
          crumbs_ld([("All entries", ""), (c["title"], path)])]
    return page(root, c["title"], body, desc=c["scope"], cls="category", path=path, ld=ld)


def entry_ld(x, path):
    """schema.org data for an entry page: what search engines show beside the link."""
    lic = x["license"] if x["license"] not in (None, "none", "other") else None
    doc = {
        "@type": "SoftwareSourceCode" if x["repo"] else "CreativeWork",
        "name": x["name"], "description": x["description"], "url": SITE + path,
        "keywords": ", ".join(x["tags"]) or None,
        "codeRepository": x["repo"],
        "programmingLanguage": GOOSE_LANG if x["repo"] else None,
        "sameAs": None if x["repo"] else x["url"],
        "license": f"https://spdx.org/licenses/{lic}.html" if lic else None,
        "dateCreated": (x["created"] or "")[:10] or None,
        "dateModified": (x["last_commit"] or "")[:10] or None,
        "version": x["latest_tag"],
    }
    return {k: v for k, v in doc.items() if v}


TAG_VER = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?$")


def swh_browse_url(rec):
    """Link to a verified Software Heritage snapshot, or None when not archived."""
    if not rec or rec.get("status") != "archived" or not rec.get("url"):
        return None
    q = urllib.parse.quote(rec["url"], safe="")
    if rec.get("snapshot"):
        return f"https://archive.softwareheritage.org/browse/snapshot/{rec['snapshot']}/directory/?origin_url={q}"
    return f"https://archive.softwareheritage.org/browse/origin/directory/?origin_url={q}"


def sorted_tags(tag_history):
    """Return [(tag_name, info)] newest/highest first."""
    def key(item):
        name, info = item
        m = TAG_VER.match(name)
        ver = tuple(int(g or 0) for g in m.groups()) if m else (-1, -1, -1, -1)
        return (not bool(info.get("deleted")), info.get("date") or info.get("first_seen") or "", ver, name)
    return sorted((tag_history or {}).items(), key=key, reverse=True)


def entry_page(x, cats, entries, ref_time, compat_doc, resolve_req, used_by, tag_history=None, swh_rec=None):
    root = "../../"
    cat = next(c for c in cats if c["id"] == x["category"])
    rows = []

    def row(k, v):
        if v:
            rows.append(f"<tr><th>{k}</th><td>{v}</td></tr>")

    row("Kind", KINDS[x["kind"]][0])
    row("Category", f'<a href="{root}c/{cat["id"]}/">{esc(cat["title"])}</a>')
    if x["repo"]:
        row("Repository", f'<a href="{esc(x["repo"])}">{esc(x["repo"].removeprefix("https://"))}</a>')
    elif x["url"]:
        row("Link", f'<a href="{esc(x["url"])}">{esc(x["url"])}</a>')
    if x["repo"] and not x["available"]:
        row("Status", '<span class="flag">The repository is gone, private, or replaced by a different one.</span>')
    if x["archived"]:
        row("Status", '<span class="flag soft">Archived by its author: read-only, no further changes.</span>')
    row("Latest tag", esc(x["latest_tag"] or "") + (f' <span class="muted">of {x["tag_count"]}</span>' if (x["tag_count"] or 0) > 1 else "")
        if x["latest_tag"] else ('<span class="flag warn">untagged</span>' if x["repo"] else ""))
    row("Default branch", esc(x["default_branch"] or ""))
    if x["last_commit"]:
        row("Last commit", f'{x["last_commit"][:10]} <span class="muted">({ago(x["last_commit"], ref_time)})</span>')
    if x["created"]:
        row("Created", x["created"][:10])
    if x["stars"] is not None and x["repo"]:
        row("Stars", str(x["stars"]))
    row("License", license_html(x) + (' <span class="muted">(stated by the project; GitHub does not detect it)</span>'
                                      if x["license_source"] == "entry" else ""))
    row("Platforms claimed", ", ".join(OSES[p] for p in x["platforms"]) or ('<span class="muted">not stated</span>' if x["kind"] not in ("learning-resource", "editor") else ""))
    if x["upstream_fork"]:
        row("Adds", esc(x["upstream_fork"]))
    swh_url = swh_browse_url(swh_rec)
    if swh_url:
        swh_dt = ((swh_rec or {}).get("last_visit") or "")[:10]
        row("Archive", f'<a href="{esc(swh_url)}">Software Heritage</a>'
            + (f' <span class="muted">(snapshot {esc(swh_dt)})</span>' if swh_dt else ""))

    native = []
    nat = x["native"]
    if nat["c"] or nat["cmake"]:
        native.append("<p>" + " and ".join(s for s, on in (("Compiles C sources", nat["c"]), ("builds a CMake project", nat["cmake"])) if on)
                      + ", so a C compiler" + (" and CMake" if nat["cmake"] else "") + " must be installed.</p>")
    cmds = {"linux": "sudo apt install ", "macos": "brew install ", "windows": ""}
    for o, label in OSES.items():
        libs = nat["system_libs"][o]
        if libs:
            native.append(f'<p class="libs"><b>{label}</b> <code>{esc(cmds[o] + " ".join(libs))}</code></p>')
    if nat["tools"]:
        native.append(f'<p>Also runs: {", ".join(f"<code>{esc(t)}</code>" for t in nat["tools"])}.</p>')
    if x["requires"]:
        lis = []
        for q in x["requires"]:
            hit = resolve_req(q["source"])
            name = f'<a href="{root}p/{hit["id"]}/">{esc(q["name"])}</a>' if hit else esc(q["name"])
            lis.append(f"<li>{name} <code>{esc(q['source'])}</code></li>")
        native.append("<p>Requires these packages (found by the build test; declare them in your root file too):</p><ul class=\"reqs\">"
                      + "".join(lis) + "</ul>")
    native_html = ""
    if native:
        native_html = "<h2>Needs</h2>" + "".join(native)
    elif x["import"]:
        native_html = '<h2>Needs</h2><p class="muted">Pure Goose: nothing to install besides Goose.</p>'

    compat_html = ""
    if x["compat"]:
        trs = []
        for o, label in OSES.items():
            r = x["compat"].get(o)
            if not r:
                continue
            s = r["status"]
            note = r.get("detail") or r.get("reason") or STATUS[s][2]
            old = older(r, (compat_doc or {}).get("goose"))
            trs.append(f'<tr><th>{label}</th><td><span class="os s-{s}{" old" if old else ""}">{STATUS[s][1]} {STATUS[s][0]}</span></td>'
                       f'<td class="muted">{esc(r.get("ref") or "")}{" · " + esc(r["entry"]) if r.get("entry") else ""}'
                       f'{" · last tested with Goose " + esc(old) if old else ""}</td>'
                       f'<td class="note">{esc(note)}</td></tr>')
        when = f' Last run {esc(compat_doc["ran_at"][:10])}' + (f', <a href="{esc(compat_doc["run_url"])}">logs</a>' if compat_doc.get("run_url") else "") + "." if compat_doc else ""
        raw_os = (compat_doc or {}).get("results", {}).get(x["id"], {})
        grouped_logs = {}
        for o, label in OSES.items():
            raw = raw_os.get(o) or {}
            log_text = (raw.get("log") or "").strip()
            if log_text and raw.get("status") in ("fail", "check"):
                stage = raw.get("stage") or ""
                grouped_logs.setdefault((stage, log_text), []).append(label)
        logs_html = ""
        for (stage, log_text), os_labels in grouped_logs.items():
            st_bit = f" ({stage})" if stage else ""
            logs_html += (f'<details class="build-log"><summary>Build log: {esc(", ".join(os_labels))}{esc(st_bit)}</summary>'
                          f'<pre><code>{esc(log_text)}</code></pre></details>')
        compat_html = (f'<h2>Builds with Goose {esc(compat_doc["goose"]) if compat_doc else ""}</h2>'
                       f'<div class="scroll"><table class="compat-one">{"".join(trs)}</table></div>'
                       f'{logs_html}<p class="muted small">'
                       f'Checked by importing it into an empty program, or by building the program, on GitHub\'s runners.{when}</p>')
    elif x["repo"] and compat_doc:
        compat_html = '<h2>Builds</h2><p class="muted">Not tested yet.</p>'

    moved_alerts = []
    for tname, info in sorted_tags(tag_history):
        if info.get("moved"):
            last_mv = info["moved"][-1]
            moved_alerts.append(
                f'<p class="flag-box"><b>Tag moved:</b> <code>{esc(tname)}</code> changed from '
                f'<code>{esc(last_mv["from"][:7])}</code> to <code>{esc(last_mv["to"][:7])}</code> '
                f'on {esc(last_mv["detected"])}. Verify the commit before upgrading.</p>'
            )
    moved_html = "".join(moved_alerts[:3])

    archive_html = ""
    if swh_url and not x["available"]:
        swh_dt = ((swh_rec or {}).get("last_visit") or "")[:10]
        archive_html = (f'<div class="archive-box"><p>This repository is unavailable at its original address, '
                        f'but Software Heritage archived a snapshot{f" on {esc(swh_dt)}" if swh_dt else ""}.</p>'
                        f'<a class="btn ghost" href="{esc(swh_url)}">Browse archive on Software Heritage</a></div>')

    use_html = ""
    if x["import"]:
        mods = (f'<p class="muted small">Other modules: {", ".join(f"<code>import {esc(m)};</code>" for m in x["import"]["modules"])}</p>'
                if x["import"]["modules"] else "")
        use_html = f'<h2>Use it</h2>{import_block(root, x, big=True)}{moved_html}{archive_html}{mods}'
    elif moved_html or archive_html:
        use_html = moved_html + archive_html

    versions_html = ""
    ordered_tags = sorted_tags(tag_history)
    if ordered_tags:
        imp = x["import"]
        can_copy = bool(imp and x["available"] and not imp.get("subdir"))

        def ver_row(tname, info):
            badges = []
            if tname == x["latest_tag"] and not info.get("deleted"):
                badges.append('<span class="os s-pass">latest</span>')
            if info.get("moved"):
                last_mv = info["moved"][-1]
                tip = f"Moved from {last_mv['from'][:7]} to {last_mv['to'][:7]} on {last_mv['detected']}"
                badges.append(f'<span class="flag warn" title="{esc(tip)}">moved</span>')
            if info.get("deleted"):
                badges.append(f'<span class="flag soft" title="No longer present on {esc(info["deleted"])}">deleted</span>')
            sha = info.get("commit") or ""
            short = sha[:7]
            if sha and x["repo"] and x["available"] and x["repo"].startswith("https://github.com/"):
                commit_cell = f'<a href="{esc(x["repo"])}/commit/{esc(sha)}"><code>{esc(short)}</code></a>'
            elif short:
                commit_cell = f'<code>{esc(short)}</code>'
            else:
                commit_cell = ""
            copy_cell = ""
            if can_copy and not info.get("deleted"):
                line = f'import {imp["name"]} from "{imp["source"]}@{tname}";'
                copy_cell = (f'<button type="button" class="copy vcopy" data-copy="{esc(line)}" '
                             f'title="Copy: {esc(line)}">{art(root, "i-clip")}<span>Copy</span></button>')
            dt = info.get("date") or info.get("first_seen") or ""
            return (f'<tr><td><code>{esc(tname)}</code> {" ".join(badges)}</td>'
                    f'<td class="muted">{esc(dt)}</td><td>{commit_cell}</td><td class="vact">{copy_cell}</td></tr>')

        head_rows = "".join(ver_row(t, i) for t, i in ordered_tags[:5])
        more_vers = ""
        if len(ordered_tags) > 5:
            rest_rows = "".join(ver_row(t, i) for t, i in ordered_tags[5:])
            more_vers = (f'<details class="build-log"><summary>Show all {len(ordered_tags)} tags</summary>'
                         f'<div class="scroll"><table class="facts-t vers-t"><tbody>{rest_rows}</tbody></table></div></details>')
        versions_html = (f'<h2>Version history <span class="muted small">({len(ordered_tags)})</span></h2>'
                         f'<div class="scroll"><table class="facts-t vers-t"><tbody>{head_rows}</tbody></table></div>{more_vers}')

    signs = []
    if x["repo"]:
        signs.append(f'<li title="GitHub stars">{art(root, "i-star", "i")}{x["stars"] or 0}</li>')
    if x["latest_tag"]:
        signs.append(f'<li title="Latest tag">{art(root, "i-tag", "i")}{esc(x["latest_tag"])}</li>')
    elif x["repo"]:
        signs.append(f'<li title="No tags yet">{art(root, "i-tag", "i")}untagged</li>')
    if x["last_commit"]:
        signs.append(f'<li title="Last commit {x["last_commit"][:10]}">{art(root, "i-clock", "i")}{ago(x["last_commit"], ref_time)}</li>')
    if x["license"]:
        lic = {"none": "no license", "other": "custom"}.get(x["license"], x["license"])
        signs.append(f'<li title="License">{art(root, "i-scale", "i")}{esc(lic)}</li>')

    link = x["repo"] or x["url"]
    on_gh = (link or "").startswith("https://github.com/")
    buttons = ""
    if link:
        buttons += (f'<a class="btn" href="{esc(link)}">{art(root, "i-github" if on_gh else "i-house", "i")}'
                    f'{"View on GitHub" if on_gh else "Open the site"}</a>')
    if x["import"] and x["import"]["line"]:
        buttons += (f'<button type="button" class="btn ghost copy" data-copy="{esc(x["import"]["line"])}">'
                    f'{art(root, "i-clip", "i")}<span>Copy import</span></button>')

    # quoted: a tag may hold "+", which a query string would read as a space ("c++" -> "c  ")
    tags = "".join(f'<a class="sprout" href="{root}?q={urllib.parse.quote(t, safe="")}#index">'
                   f'{art(root, "i-sprout", "i")}{esc(t)}</a>' for t in x["tags"])
    deps = used_by.get(x["id"], [])
    used_html = ""
    if deps:
        def dep_li(e):
            return (f'<li><a href="{root}p/{e["id"]}/">{packet(root, e["kind"], "packet sm")}<span><b>{esc(e["name"])}</b>'
                    f'<span class="muted">by {esc(owner(e))} · {KINDS[e["kind"]][0].lower()}</span></span></a></li>')
        head_lis = "".join(dep_li(e) for e in deps[:6])
        tail = ""
        if len(deps) > 6:
            tail = (f'<details class="more-deps"><summary>Show {len(deps) - 6} more</summary>'
                    f'<ul class="similar">{"".join(dep_li(e) for e in deps[6:])}</ul></details>')
        used_html = f'<div class="paper side-note"><h2>Used by ({len(deps)})</h2><ul class="similar">{head_lis}</ul>{tail}</div>'
    badge_md = f'[![Goose Package Index]({SITE}badges/{x["id"]}.svg)]({SITE}p/{x["id"]}/)'
    badge_html = (f'<div class="paper side-note badge-note"><h2>Badge</h2>'
                  f'<p class="badge-preview"><img src="{root}badges/{x["id"]}.svg" alt="{esc(x["name"])} on Goose Package Index" height="20"></p>'
                  f'<div class="code sm"><code>{esc(badge_md)}</code>'
                  f'<button type="button" class="copy" data-copy="{esc(badge_md)}">{art(root, "i-clip")}<span>Copy</span></button></div>'
                  f'<p class="muted small badge-hint">Paste into your README to link here.</p></div>')
    similar = find_similar(x, entries)
    sim = ""
    if similar:
        same_cat = all(e["category"] == x["category"] for e in similar)
        sim_title = f'Similar in {esc(cat["title"])}' if same_cat else "Similar projects"
        sim = (f'<div class="paper side-note"><h2>{sim_title}</h2><ul class="similar">' + "".join(
            f'<li><a href="{root}p/{e["id"]}/">{packet(root, e["kind"], "packet sm")}<span><b>{esc(e["name"])}</b>'
            f'<span class="muted">by {esc(owner(e))} · {esc(e["description"][:58])}{"…" if len(e["description"]) > 58 else ""}</span></span></a></li>'
            for e in similar) + "</ul></div>")
    au = author_of(x)
    by_html = f'<a href="{root}u/{au[0]}/">{esc(au[1])}</a>' if au else esc(owner(x))
    edit = f"{SOURCE}/edit/main/packages/{x['id']}.toml"
    body = f"""<p class="crumbs"><span class="strip"><a href="{root}">All entries</a> / <a href="{root}c/{cat['id']}/">{esc(cat['title'])}</a></span></p>
<article class="entry">
<div class="entry-main">
<header class="paper entry-head">
{packet(root, x['kind'], "packet lg")}
<div class="entry-title"><h1>{esc(x['name'])}</h1><p class="by">by {by_html} · {KINDS[x['kind']][0].lower()}</p>
<p class="lede">{esc(x['description'])}</p></div>
<div class="entry-btns">{buttons}</div>
</header>
{f'<ul class="signs">{"".join(signs)}</ul>' if signs else ''}
<div class="sheet-wrap">
<section class="paper sheet">
{use_html}
{compat_html}
{native_html}
{versions_html}
<h2>Facts</h2><div class="scroll"><table class="facts-t">{''.join(rows)}</table></div>
<p class="small muted edit">Something wrong here? <a href="{edit}">Edit this entry</a> or <a href="{SOURCE}/issues/new?title={esc(x['id'])}">open an issue</a>. {art(root, "foot", "i foot-mark")}</p>
</section></div>
</div>
<aside class="entry-side">
{f'<div class="paper side-note"><h2>Tags</h2><div class="sprouts big">{tags}</div></div>' if tags else ''}
{used_html}
{badge_html}
{sim}
</aside>
</article>"""
    path = f"p/{x['id']}/"
    trail = [("All entries", ""), (cat["title"], f"c/{cat['id']}/"), (x["name"], path)]
    return page(root, x["name"], body, desc=x["description"], cls="entry-page", path=path,
                ld=[entry_ld(x, path), crumbs_ld(trail)])


def compat_page(cats, entries, compat_doc):
    root = "../"
    tested = [x for x in entries if x["compat"] and any(r["status"] != "skip" for r in x["compat"].values())]
    if not compat_doc:
        body = """<h1><span class="strip">Compatibility</span></h1><p class="sub"><span class="strip">The first build test has not run yet. It builds every package
and program against the latest Goose release on Linux, macOS and Windows, weekly.</span></p>"""
        return page(root, "Compatibility", body, active="compat/", cls="compat", path="compat/")
    counts = {o: {s: 0 for s in STATUS} for o in OSES}
    for x in entries:
        for o in OSES:
            s = compat_status(x, o)
            if s:
                counts[o][s] += 1
    summ = "".join(f'<li><b>{label}</b>' + "".join(
        f'<span class="os s-{s}">{STATUS[s][1]} {counts[o][s]} {STATUS[s][0]}</span>' for s in ("pass", "check", "fail"))
        + "</li>" for o, label in OSES.items())
    rows = []
    for x in tested:
        cells = []
        sts = []
        has_stale = False
        for o in OSES:
            r = (x["compat"] or {}).get(o) or {}
            s = r.get("status")
            if s:
                sts.append(s)
                tip = r.get("detail") or r.get("reason") or STATUS[s][2]
                old = older(r, compat_doc.get("goose"))
                if old:
                    has_stale = True
                    tip = f"Last tested with Goose {old}. {tip}"
                cells.append(f'<td class="c"><span class="dot s-{s}{" old" if old else ""}" title="{esc(tip)}">{STATUS[s][1]}</span></td>')
            else:
                cells.append('<td class="c"></td>')
        claims = "".join(OSES[p][0] for p in x["platforms"])
        ref = next((r.get("ref") for r in x["compat"].values() if r.get("ref")), "")
        all_pass = int(len(sts) == len(OSES) and all(s == "pass" for s in sts))
        rows.append(
            f'<tr data-text="{esc((x["name"] + " " + x["id"]).lower())}" data-kind="{esc(x["kind"])}" '
            f'data-st="{esc(" ".join(sorted(set(sts))))}" data-allpass="{all_pass}" data-stale="{int(has_stale)}">'
            f'<td class="nm">{packet(root, x["kind"], "packet xs")}<a href="{root}p/{x["id"]}/">{esc(x["name"])}</a></td>'
            f'<td class="muted">{esc(ref)}</td>'
            f'{"".join(cells)}<td class="muted" title="Platforms the author claims">{claims}</td></tr>'
        )
    run = f' (<a href="{esc(compat_doc["run_url"])}">run logs</a>)' if compat_doc.get("run_url") else ""
    body = f"""<h1><span class="strip">Compatibility</span></h1>
<p class="sub"><span class="strip">Every package and program with a buildable entry point, built against Goose {esc(compat_doc['goose'])}
on GitHub's Linux, macOS and Windows runners on {esc((compat_doc.get('ran_at') or '')[:10])}{run}.</span>
<span class="strip">A package is imported into an empty program, its requirements added as the compiler asks for them, then built.
<a href="{root}stats/">Release history and regressions</a>.</span></p>
<ul class="signs os-signs">{summ}</ul>
<section class="paper sheet matrix-sheet">
<p class="legend"><span class="os s-pass">✓ builds</span> <span class="os s-check">◐ typechecks, native build failed</span>
<span class="os s-fail">✕ fails to fetch or typecheck</span> <span class="os s-skip">– not built</span>
<span class="os s-pass old">faded</span> <span class="muted">a result from an earlier Goose release · hover a mark for the first error</span></p>
<div class="matrix-bar">
<div class="sign small-sign"><label class="sr" for="cq">Filter by name</label><input id="cq" type="search" placeholder="Filter by name…" autocomplete="off">{art(root, "i-search")}</div>
<select id="cs" class="mselect" aria-label="Status filter"><option value="">Any status</option><option value="fail">Failing on any OS</option><option value="check">Checks only on any OS</option><option value="allpass">Builds on all 3 OSes</option><option value="stale">Earlier Goose release</option></select>
<select id="ck" class="mselect" aria-label="Kind filter"><option value="">Any kind</option><option value="importable">Packages &amp; bindings</option><option value="program">Apps &amp; tools</option></select>
<span class="muted small mcount" id="ccount" aria-live="polite">{len(tested)} entries</span>
</div>
<div class="scroll"><table class="matrix" id="matrix"><thead><tr><th>Entry</th><th>Ref</th><th>Linux</th><th>macOS</th><th>Windows</th><th title="Platforms the author claims">Claims</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
</section>"""
    return page(root, "Compatibility", body, desc="Which Goose packages build on Linux, macOS and Windows.", active="compat/",
                cls="compat", path="compat/")


def about_page(entries):
    root = "../"
    cand = ROOT / "discovery" / "candidates.csv"
    n_cand = sum(1 for _ in cand.open(encoding="utf-8")) - 1 if cand.exists() else 0
    body = f"""<div class="about">
<article class="paper sheet prose">
<h1>About the index</h1>
<p class="lede">A searchable list of what people are building with and for <a href="{UPSTREAM}">Goose</a>,
the memory-safe systems language with no heap. Goose has no package registry on purpose: a package is a git
repository and an <code>import</code> line. This index only makes those repositories findable.</p>
<h2>An index, not a registry</h2>
<p>Every entry links to its author's own repository. Nothing is hosted, mirrored or vendored here, and nothing is
published through it: authors keep full control of their code and their releases. The import lines are built from
each project's latest git tag.</p>
<h2>How the list was made</h2>
<p>{n_cand} candidate repositories were collected from GitHub repository, code and topic search, every fork of
<code>aardappel/goose</code>, the upstream issues, pull requests and discussions, and the links in the READMEs of
verified Goose projects. Each was kept or dropped by reading its files, not its name: the many unrelated projects
called goose (a Go database migration tool, an AI agent, other small languages) are excluded.
<a href="{SOURCE}/blob/main/discovery/candidates.csv">The full record</a> gives a reason for every decision.
{len(entries)} entries made it in. Descriptions are written for this index rather than copied: a check rejects
any that repeats six words in a row of the repository's GitHub description, and review catches wording taken
from a README.</p>
<h2>What updates by itself</h2>
<ul><li>Daily: latest tag, full tag history with commit tracking (flagging moved or deleted tags), default branch, last commit, stars, archived state and detected license, from GitHub.</li>
<li>Daily: public repositories with an open SPDX license are submitted to <a href="https://archive.softwareheritage.org/">Software Heritage</a> so archived snapshots stay browsable if a repository disappears.</li>
<li>Weekly: the <a href="{root}compat/">build test</a> on Linux, macOS and Windows against the latest Goose release.</li>
<li>Weekly: a scout repeats the search for new projects, adds confident finds that pass validation, and lists doubtful ones in an issue for a person to check.</li>
<li>By pull request: edits to existing descriptions, categories and native requirements.</li></ul>
<h2>Add or fix an entry</h2>
<p>Add a file <code>packages/&lt;owner&gt;-&lt;repo&gt;.toml</code> in a pull request; the
<a href="{CONTRIBUTE}">contributing guide</a> has a template. Checks run on the pull request,
including a build test of the new entry.</p>
<h2>For tools</h2>
<p><a href="{root}index.json"><code>index.json</code></a> holds every entry with its import line, native requirements,
the packages it requires and its build results. The format is <a href="{SOURCE}/blob/main/docs/index-json.md">documented</a>,
versioned and described by a <a href="{root}schema/index.schema.json">JSON Schema</a>; package managers such as barn can read it directly.
For AI assistants and coding agents, <a href="{root}llms.txt"><code>llms.txt</code></a> and
<a href="{root}llms-full.txt"><code>llms-full.txt</code></a> expose the catalog in plain Markdown.
Atom feeds list <a href="{root}feed.xml">new projects</a> and <a href="{root}releases.xml">tagged releases</a>.</p>
<h2>Licenses</h2>
<p>The index's code is MIT licensed and its data, descriptions included, is CC0. Each listed project has its own
license; entries without one are flagged, because without a license nobody may legally reuse that code.</p>
<p class="muted">Not affiliated with the Goose project or its authors.</p>
</article>
</div>"""
    return page(root, "About", body, desc="How the Goose Package Index is made, what updates by itself, and how to add a project.",
                active="about/", cls="about-page", path="about/")


def not_found():
    root = "/goose-index/"  # same origin on Pages, which sprite <use> needs
    body = f"""<section class="lost">
<div class="paper lost-sign"><h1>The goose took this page.</h1></div>
<p class="lost-hint"><span class="strip">Nothing lives at this address, or it waddled off.</span></p>
<a class="btn" href="{SITE}">Back to the index {art(root, "foot", "i")}</a>
</section>"""
    return page(root, "Not found", body, cls="lost-page")


BADGE_COLORS = {
    "pass": ("#D5E8C4", "#A8C98F", "#2D5728"),
    "check": ("#F5E2B0", "#DEC077", "#85600A"),
    "fail": ("#F2D0C4", "#DDA492", "#993822"),
    "skip": ("#E6E0D2", "#CFC6B2", "#625D54"),
}


def badge_glyph(status, ox):
    fg = BADGE_COLORS[status][2]
    if status == "pass":
        return f'<path d="M{ox+1.2} 10.1l2.1 2.2 4.1-4.5" fill="none" stroke="{fg}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    if status == "check":
        return (f'<path d="M{ox+4.2} 6.4a3.6 3.6 0 0 0 0 7.2Z" fill="{fg}"/>'
                f'<circle cx="{ox+4.2}" cy="10" r="3.6" fill="none" stroke="{fg}" stroke-width="1.3"/>')
    if status == "fail":
        return f'<path d="M{ox+1.8} 7.4l4.8 4.8M{ox+6.6} 7.4l-4.8 4.8" fill="none" stroke="{fg}" stroke-width="1.7" stroke-linecap="round"/>'
    return f'<path d="M{ox+1.6} 10h5.2" fill="none" stroke="{fg}" stroke-width="1.8" stroke-linecap="round"/>'


def badge_svg(x, compat_doc):
    """Self-contained 20px SVG badge for an entry's README."""
    left_w = 101
    font = "Verdana,Geneva,DejaVu Sans,sans-serif"
    parts = []
    has_compat = bool(x["compat"] and any(r["status"] != "skip" for r in x["compat"].values()))
    if has_compat:
        ver = ((compat_doc or {}).get("goose") or "goose")[:12]
        ver_w = max(48, len(ver) * 7 + 14)
        chip_w = 30
        total_w = left_w + ver_w + chip_w * 3
        x0 = left_w
        parts.append(f'<rect x="{x0}" y="0" width="{ver_w}" height="20" fill="#DFD4BA"/>')
        parts.append(f'<rect x="{x0}" y="0" width="{ver_w}" height="18.5" fill="#F3EDE0"/>')
        parts.append(f'<text x="{x0 + ver_w / 2:.1f}" y="13.4" text-anchor="middle" fill="#2B2B2B" font-family="{font}" font-size="10.5" font-weight="600">{esc(ver)}</text>')
        x0 += ver_w
        os_desc = []
        for o, letter in (("linux", "L"), ("macos", "M"), ("windows", "W")):
            st = compat_status(x, o) or "skip"
            st = st if st in BADGE_COLORS else "skip"
            bg, lip, fg = BADGE_COLORS[st]
            parts.append(f'<rect x="{x0}" y="0" width="{chip_w}" height="20" fill="{lip}"/>')
            parts.append(f'<rect x="{x0}" y="0" width="{chip_w}" height="18.5" fill="{bg}"/>')
            parts.append(f'<line x1="{x0}" y1="0" x2="{x0}" y2="20" stroke="#000" stroke-opacity=".12" stroke-width="1"/>')
            parts.append(badge_glyph(st, x0 + 4.5))
            parts.append(f'<text x="{x0 + 20.5}" y="13.4" text-anchor="middle" fill="{fg}" font-family="{font}" font-size="10.5" font-weight="700">{letter}</text>')
            os_desc.append(f"{OSES[o]} {STATUS[st][0]}")
            x0 += chip_w
        title = f"Goose Package Index: {x['name']} ({ver}: {', '.join(os_desc)})"
    else:
        label = (x["latest_tag"] or "listed")[:18]
        rw = max(50, len(label) * 7 + 16)
        total_w = left_w + rw
        parts.append(f'<rect x="{left_w}" y="0" width="{rw}" height="20" fill="#DFD4BA"/>')
        parts.append(f'<rect x="{left_w}" y="0" width="{rw}" height="18.5" fill="#F3EDE0"/>')
        parts.append(f'<text x="{left_w + rw / 2:.1f}" y="13.4" text-anchor="middle" fill="#2B2B2B" font-family="{font}" font-size="10.5" font-weight="600">{esc(label)}</text>')
        title = f"Goose Package Index: {x['name']} ({label})"
    foot = ('<g transform="translate(6 3.4) scale(0.42)">'
            '<path d="M16 30L9.6 20.5L3.4 10.4Q2.6 6.6 6.4 7.6L12.2 13.2L13.4 4.2Q16 .8 18.6 4.2L19.8 13.2L25.6 7.6Q29.4 6.6 28.6 10.4L22.4 20.5Z" '
            'fill="#F28C28" stroke="#B9651A" stroke-width="2" stroke-linejoin="round"/></g>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="20" viewBox="0 0 {total_w} 20" role="img" aria-label="{esc(title)}">'
        f'<title>{esc(title)}</title>'
        f'<clipPath id="r"><rect width="{total_w}" height="20" rx="4"/></clipPath>'
        f'<g clip-path="url(#r)">'
        f'<rect width="{left_w}" height="20" fill="#46704A"/>'
        f'<rect width="{left_w}" height="18.5" fill="#5E8C61"/>'
        f'{"".join(parts)}'
        f'</g>'
        f'<rect x=".5" y=".5" width="{total_w - 1}" height="19" rx="3.5" fill="none" stroke="#3F6642" stroke-opacity=".55"/>'
        f'{foot}'
        f'<text x="22.5" y="13.4" fill="#FFFFFF" font-family="{font}" font-size="10.5" font-weight="700">goose-index</text>'
        f'</svg>\n'
    )


def authors_page(authors, total_repo_entries):
    root = "../"
    rows = []
    for g in authors:
        counts = []
        for k, (sing, plur) in KINDS.items():
            n = sum(1 for x in g["entries"] if x["kind"] == k)
            if n:
                counts.append(f"{n} {sing.lower() if n == 1 else plur.lower()}")
        n_ent = len(g["entries"])
        rows.append(
            f'<tr data-text="{esc((g["name"] + " " + g["slug"]).lower())}">'
            f'<td class="nm"><a href="{root}u/{g["slug"]}/">{esc(g["name"])}</a></td>'
            f'<td class="num">{n_ent}</td>'
            f'<td class="muted">{esc(", ".join(counts))}</td>'
            f'<td class="num">{art(root, "i-star", "i star")} {g["stars"]}</td></tr>'
        )
    body = f"""<p class="crumbs"><span class="strip"><a href="{root}">All entries</a> / Authors</span></p>
<h1><span class="strip">Authors</span></h1>
<p class="sub"><span class="strip">{len(authors)} authors across {total_repo_entries} repositories.</span></p>
<section class="paper sheet matrix-sheet">
<div class="sign small-sign"><label class="sr" for="aq">Filter authors</label><input id="aq" type="search" placeholder="Filter authors…" autocomplete="off">{art(root, "i-search")}</div>
<div class="scroll"><table class="matrix authors-t" id="authors-t"><thead><tr><th>Author</th><th class="num">Entries</th><th>Breakdown</th><th class="num">Stars</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
</section>"""
    ld = [{"@type": "CollectionPage", "name": "Authors", "description": "Authors of Goose projects in the index.",
           "url": SITE + "u/", "isPartOf": {"@type": "WebSite", "name": SITE_NAME, "url": SITE}},
          crumbs_ld([("All entries", ""), ("Authors", "u/")])]
    return page(root, "Authors", body, desc="Browse Goose packages, tools and apps by author.", cls="compat authors-page", path="u/", ld=ld)


def author_page(g, cats, ref_time, compat_doc):
    root = "../../"
    cats_by_id = {c["id"]: c for c in cats}
    items = g["entries"]
    counts = []
    for k, (sing, plur) in KINDS.items():
        n = sum(1 for x in items if x["kind"] == k)
        if n:
            counts.append(f"{n} {sing.lower() if n == 1 else plur.lower()}")
    passing = sum(1 for x in items if x["compat"] and all(compat_status(x, o) == "pass" for o in OSES))
    tested = sum(1 for x in items if x["compat"] and any(r["status"] != "skip" for r in x["compat"].values()))
    on_gh = g["url"].startswith("https://github.com/")
    signs = [
        f'<li title="Entries">{art(root, "i-box", "i")}{len(items)} {"entry" if len(items) == 1 else "entries"}</li>',
        f'<li title="Total stars">{art(root, "i-star", "i")}{g["stars"]} stars</li>',
    ]
    if tested:
        signs.append(f'<li title="Build cleanly on Linux, macOS and Windows">{art(root, "i-check", "i")}{passing}/{tested} build on all 3 OSes</li>')
    profile_btn = f'<a class="btn" href="{esc(g["url"])}">{art(root, "i-github" if on_gh else "i-house", "i")}{"View on GitHub" if on_gh else "Open profile"}</a>'
    body = f"""<p class="crumbs"><span class="strip"><a href="{root}">All entries</a> / <a href="{root}u/">Authors</a> / {esc(g["name"])}</span></p>
<div class="author-head">
<div><h1><span class="strip">{esc(g["name"])}</span></h1>
<p class="sub"><span class="strip">{esc(", ".join(counts))}.</span></p></div>
<div class="author-act">{profile_btn}</div>
</div>
<ul class="signs">{"".join(signs)}</ul>
<div class="board-wrap solo">
<div class="board"><ol class="cards">{"".join(card(x, root, cats_by_id, ref_time, (compat_doc or {}).get("goose")) for x in items)}</ol></div></div>"""
    path = f"u/{g['slug']}/"
    desc = f"{len(items)} Goose {'project' if len(items) == 1 else 'projects'} by {g['name']}: {', '.join(counts)}."
    ld = [{"@type": "ProfilePage", "name": g["name"], "url": SITE + path,
           "mainEntity": {"@type": "Person", "name": g["name"], "sameAs": g["url"]}},
          crumbs_ld([("All entries", ""), ("Authors", "u/"), (g["name"], path)])]
    return page(root, g["name"], body, desc=desc, cls="category author-page", path=path, ld=ld)


HIST_CHAR = {"p": "pass", "c": "check", "f": "fail", "s": "skip"}


def status_strip(code):
    """Render a compact 3-OS status triplet from a 3-char history string like 'ppp'."""
    out = []
    for ch, label in zip(code, OSES.values()):
        st = HIST_CHAR.get(ch)
        if st:
            out.append(f'<span class="os s-{st}" title="{label}: {STATUS[st][0]}">{STATUS[st][1]} {label[0]}</span>')
        else:
            out.append(f'<span class="os s-skip" title="{label}: not tested">– {label[0]}</span>')
    return '<span class="oses">' + "".join(out) + "</span>"


def stack_bar(c):
    """Inline 3-segment pass/check/fail bar with percentage."""
    p, ch, f = c.get("pass", 0), c.get("check", 0), c.get("fail", 0)
    tot = p + ch + f
    if not tot:
        return '<span class="muted">–</span>'
    pw, cw, fw = p * 100 / tot, ch * 100 / tot, f * 100 / tot
    pct = round(p * 100 / tot)
    tip = f"{p} builds, {ch} checks only, {f} fails ({tot} tested)"
    return (f'<div class="sbar-wrap" title="{esc(tip)}"><div class="sbar">'
            f'<span class="sb-pass" style="width:{pw:.1f}%"></span>'
            f'<span class="sb-check" style="width:{cw:.1f}%"></span>'
            f'<span class="sb-fail" style="width:{fw:.1f}%"></span></div>'
            f'<span class="sbar-pct">{pct}%</span></div>')


def metric_bar(label, value, total, href=None, extra=""):
    pct = round(value * 100 / total) if total else 0
    lbl = f'<a href="{href}">{esc(label)}</a>' if href else esc(label)
    return (f'<div class="mbar-row"><div class="mbar-head"><span>{lbl}</span>'
            f'<span class="muted">{value}{extra}</span></div>'
            f'<div class="mbar-track"><span style="width:{pct}%"></span></div></div>')


def stats_page(cats, entries, compat_doc, history_doc, authors, used_by):
    root = "../"
    by_id = {x["id"]: x for x in entries}
    rels = (history_doc or {}).get("releases", [])
    latest = rels[-1] if rels else None

    # Top wooden summary plaques
    signs = [
        f'<li>{art(root, "i-box", "i")}{len(entries)} entries</li>',
        f'<li>{art(root, "i-people", "i")}{len(authors)} authors</li>',
    ]
    if latest:
        lc = latest["counts"]["linux"]
        ltot = lc["pass"] + lc["check"] + lc["fail"]
        lpct = round(lc["pass"] * 100 / ltot) if ltot else 0
        signs.append(f'<li title="Linux build pass rate on Goose {esc(latest["goose"])}">{art(root, "i-check", "i")}{lc["pass"]}/{ltot} build on Linux ({lpct}%)</li>')
        signs.append(f'<li>{art(root, "i-tag", "i")}{len(rels)} Goose {"release" if len(rels) == 1 else "releases"}</li>')

    # Crater release timeline table + diffs
    crater_html = ""
    if rels:
        trows = []
        for i, r in enumerate(rels):
            n_reg, n_fix = len(r.get("regressed", [])), len(r.get("fixed", []))
            if i == 0:
                chg = '<span class="muted">baseline</span>'
            else:
                bits = []
                if n_reg:
                    bits.append(f'<span class="os s-fail">-{n_reg} broke</span>')
                if n_fix:
                    bits.append(f'<span class="os s-pass">+{n_fix} fixed</span>')
                chg = " ".join(bits) if bits else '<span class="muted">no change</span>'
            g_label = esc(r["goose"])
            if r.get("run_url"):
                g_label = f'<a href="{esc(r["run_url"])}">{g_label}</a>'
            trows.append(
                f'<tr><td class="nm">{g_label}</td>'
                f'<td class="muted">{esc((r.get("ran_at") or "")[:10])}</td>'
                f'<td class="num">{r.get("entries", 0)}</td>'
                f'<td>{stack_bar(r["counts"]["linux"])}</td>'
                f'<td>{stack_bar(r["counts"]["macos"])}</td>'
                f'<td>{stack_bar(r["counts"]["windows"])}</td>'
                f'<td>{chg}</td></tr>'
            )

        def diff_list(items, show_err=False):
            if not items:
                return '<p class="muted small">None.</p>'
            lis = []
            for d in items:
                e = by_id.get(d["id"])
                nm = f'<a href="{root}p/{d["id"]}/">{esc(e["name"])}</a>' if e else esc(d["id"])
                err = ""
                if show_err and e and e.get("compat"):
                    for o in d.get("oses", []):
                        det = (e["compat"].get(o) or {}).get("detail")
                        if det:
                            err = f'<div class="diff-err muted">{esc(det[:140])}</div>'
                            break
                lis.append(f'<li><div class="diff-row"><b>{nm}</b><span class="diff-tr">{status_strip(d["from"])} → {status_strip(d["to"])}</span></div>{err}</li>')
            return '<ul class="diff-list">' + "".join(lis) + "</ul>"

        diffs_html = []
        transitions = [(rels[i - 1]["goose"], rels[i]) for i in range(len(rels) - 1, 0, -1)]
        for idx, (prev_g, r) in enumerate(transitions):
            n_reg, n_fix = len(r["regressed"]), len(r["fixed"])
            head_txt = f'{esc(prev_g)} → {esc(r["goose"])}: {n_reg} {"regression" if n_reg == 1 else "regressions"}, {n_fix} fixed'
            inner = (f'<div class="diff-cols">'
                     f'<div><h3>Regressions ({n_reg})</h3>{diff_list(r["regressed"], show_err=(idx == 0))}</div>'
                     f'<div><h3>Fixed ({n_fix})</h3>{diff_list(r["fixed"])}</div></div>')
            if idx == 0:
                diffs_html.append(f'<div class="diff-latest"><h3>Latest release diff: {head_txt}</h3>{inner}</div>')
            else:
                diffs_html.append(f'<details class="build-log diff-older"><summary>{head_txt}</summary>{inner}</details>')

        crater_html = f"""<section class="paper sheet stats-sheet">
<h2>Compatibility across Goose releases</h2>
<p class="muted">How the ecosystem compiles as Goose evolves. Each bar shows passing, typecheck-only and failing builds across all tested packages and programs (<a href="{root}compat/">full matrix</a>).</p>
<div class="scroll"><table class="matrix crater-t"><thead><tr><th>Release</th><th>Tested</th><th class="num">Entries</th><th>Linux</th><th>macOS</th><th>Windows</th><th>Changes</th></tr></thead>
<tbody>{"".join(trows)}</tbody></table></div>
{"".join(diffs_html)}
</section>"""

    # Health & licensing metrics
    n = len(entries) or 1
    imp_entries = [x for x in entries if x["kind"] in ("package", "binding")]
    n_imp = len(imp_entries) or 1
    n_tagged = sum(1 for x in imp_entries if x["latest_tag"])
    n_pure = sum(1 for x in imp_entries if not x["native"]["c"] and not x["native"]["cmake"])
    n_licensed = sum(1 for x in entries if x["license"] not in (None, "none"))
    n_avail = sum(1 for x in entries if x["available"])
    health_bars = "".join([
        metric_bar("Importable packages & bindings", len(imp_entries), n, extra=f" / {n} ({round(len(imp_entries)*100/n)}%)"),
        metric_bar("Tagged releases (importable)", n_tagged, n_imp, extra=f" / {n_imp} ({round(n_tagged*100/n_imp)}%)"),
        metric_bar("Pure Goose, no C/CMake (importable)", n_pure, n_imp, extra=f" / {n_imp} ({round(n_pure*100/n_imp)}%)"),
        metric_bar("Entries with a license", n_licensed, n, extra=f" / {n} ({round(n_licensed*100/n)}%)"),
        metric_bar("Available repositories", n_avail, n, extra=f" / {n} ({round(n_avail*100/n)}%)"),
    ])

    lic_counts = {}
    for x in entries:
        lic = x["license"] or "unknown"
        lic_counts[lic] = lic_counts.get(lic, 0) + 1
    top_lics = sorted(lic_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:7]
    max_lic = top_lics[0][1] if top_lics else 1
    lic_bars = "".join(metric_bar("No license" if k == "none" else k, v, max_lic, extra=f" ({round(v*100/n)}%)") for k, v in top_lics)

    # Most depended on + by kind
    top_deps = sorted(((by_id[k], len(v)) for k, v in used_by.items() if k in by_id), key=lambda kv: (-kv[1], kv[0]["name"].lower()))[:10]
    max_dep = top_deps[0][1] if top_deps else 1
    deps_bars = ("".join(metric_bar(f'{e["name"]} ({owner(e)})', cnt, max_dep, href=f'{root}p/{e["id"]}/', extra=f' {"dependent" if cnt == 1 else "dependents"}') for e, cnt in top_deps)
                 if top_deps else '<p class="muted">No reverse dependencies recorded yet.</p>')

    kind_counts = [(KINDS[k][1], sum(1 for x in entries if x["kind"] == k), k) for k in KINDS]
    max_kind = max((v for _, v, _ in kind_counts), default=1)
    kind_bars = "".join(metric_bar(label, v, max_kind, href=f"{root}?kind={k}#index") for label, v, k in kind_counts if v)

    # Categories breakdown
    sorted_cats = sorted((c for c in cats if c["count"]), key=lambda c: (-c["count"], c["title"]))
    max_cat = sorted_cats[0]["count"] if sorted_cats else 1
    cat_bars = "".join(metric_bar(c["title"], c["count"], max_cat, href=f"{root}c/{c['id']}/") for c in sorted_cats)

    body = f"""<p class="crumbs"><span class="strip"><a href="{root}">All entries</a> / Stats</span></p>
<h1><span class="strip">Stats &amp; release history</span></h1>
<p class="sub"><span class="strip">Build compatibility across Goose releases, ecosystem health and dependency leaders.</span></p>
<ul class="signs">{"".join(signs)}</ul>
{crater_html}
<div class="stats-grid">
<section class="paper sheet stats-sheet">
<h2>Ecosystem health</h2>
<div class="mbars">{health_bars}</div>
<h2>Top licenses</h2>
<div class="mbars">{lic_bars}</div>
</section>
<section class="paper sheet stats-sheet">
<h2>Most depended on</h2>
<p class="muted small">Packages required by other indexed entries during build tests.</p>
<div class="mbars">{deps_bars}</div>
<h2>By kind</h2>
<div class="mbars">{kind_bars}</div>
</section>
</div>
<section class="paper sheet stats-sheet">
<h2>Categories</h2>
<div class="mbars cols">{cat_bars}</div>
<h2>Subscribe (Atom / RSS)</h2>
<p class="muted">Follow new Goose projects or tagged releases in any feed reader or Discord bot:
<a href="{root}feed.xml"><code>feed.xml</code></a> (new projects) ·
<a href="{root}releases.xml"><code>releases.xml</code></a> (tagged releases).</p>
</section>"""
    ld = [{"@type": "WebPage", "name": "Stats and release history", "url": SITE + "stats/",
           "isPartOf": {"@type": "WebSite", "name": SITE_NAME, "url": SITE}},
          crumbs_ld([("All entries", ""), ("Stats", "stats/")])]
    return page(root, "Stats", body, desc="Goose ecosystem statistics, compatibility across compiler releases and dependency leaders.",
                active="stats/", cls="compat stats-page", path="stats/", ld=ld)


def atom_entry_summary(x, compat_doc):
    bits = [x["description"]]
    if x["import"] and x["import"]["line"]:
        bits.append(x["import"]["line"])
    meta = [KINDS[x["kind"]][0]]
    if x["latest_tag"]:
        meta.append(x["latest_tag"])
    if x["license"]:
        meta.append("no license" if x["license"] == "none" else x["license"])
    if x["compat"]:
        st = [f"{OSES[o][0]}:{x['compat'][o]['status']}" for o in OSES if o in x["compat"] and x["compat"][o]["status"] != "skip"]
        if st:
            g = (compat_doc or {}).get("goose") or ""
            meta.append((f"Goose {g} " if g else "") + " ".join(st))
    bits.append(" · ".join(meta))
    return "\n\n".join(bits)


def atom_feed(filename, title, subtitle, items, cats_by_id, compat_doc, at):
    rows = []
    for item_id, item_title, updated, x in items:
        cat = cats_by_id[x["category"]]
        au = author_of(x)
        au_xml = (f"<author><name>{esc(au[1])}</name><uri>{esc(SITE + 'u/' + au[0] + '/')}</uri></author>"
                  if au else f"<author><name>{esc(owner(x))}</name></author>")
        related = f'<link rel="related" href="{esc(x["url"])}"/>' if x.get("url") else ""
        rows.append(
            f"  <entry>\n"
            f"    <id>{esc(item_id)}</id>\n"
            f"    <title>{esc(item_title)}</title>\n"
            f"    <updated>{esc(updated)}</updated>\n"
            f'    <link rel="alternate" type="text/html" href="{esc(x["page"])}"/>\n'
            + (f"    {related}\n" if related else "")
            + f"    {au_xml}\n"
            f'    <category term="{esc(cat["id"])}" label="{esc(cat["title"])}"/>\n'
            f'    <summary type="text">{esc(atom_entry_summary(x, compat_doc))}</summary>\n'
            f"  </entry>"
        )
    feed_updated = items[0][2] if items else at
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        f"  <id>{esc(SITE + filename)}</id>\n"
        f"  <title>{esc(title)}</title>\n"
        f"  <subtitle>{esc(subtitle)}</subtitle>\n"
        f"  <updated>{esc(feed_updated)}</updated>\n"
        f'  <link rel="self" type="application/atom+xml" href="{esc(SITE + filename)}"/>\n'
        f'  <link rel="alternate" type="text/html" href="{esc(SITE)}"/>\n'
        + ("\n".join(rows) + "\n" if rows else "")
        + "</feed>\n"
    )


def feed_new_xml(cats, entries, compat_doc, at):
    cats_by_id = {c["id"]: c for c in cats}
    fresh = sorted((x for x in entries if x["created"] and x["available"]),
                   key=lambda x: (x["created"], x["id"]), reverse=True)[:50]
    items = [(x["page"], f'{x["name"]} ({KINDS[x["kind"]][0].lower()})', x["created"], x) for x in fresh]
    return atom_feed("feed.xml", f"{SITE_NAME}: New projects",
                     "Newest libraries, bindings, tools and applications in the Goose Package Index.",
                     items, cats_by_id, compat_doc, at)


def feed_releases_xml(cats, entries, compat_doc, at):
    cats_by_id = {c["id"]: c for c in cats}
    tagged = sorted((x for x in entries if x["latest_tag"] and x["last_commit"] and x["available"]),
                    key=lambda x: (x["last_commit"], x["id"]), reverse=True)[:50]
    items = [(f'{x["page"]}#{urllib.parse.quote(x["latest_tag"], safe="")}',
              f'{x["name"]} {x["latest_tag"]}', x["last_commit"], x) for x in tagged]
    return atom_feed("releases.xml", f"{SITE_NAME}: Tagged releases",
                     "Recently updated tagged releases in the Goose Package Index.",
                     items, cats_by_id, compat_doc, at)


def name_tokens(name):
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t and t != "goose"}


def find_similar(x, entries, limit=4):
    """Rank alternatives by shared name/tags, category and kind so duplicates appear together."""
    xtags = set(x["tags"])
    xname = x["name"].lower()
    xtoks = name_tokens(x["name"])
    scored = []
    for e in entries:
        if e["id"] == x["id"] or not e["available"]:
            continue
        score = 0
        if e["name"].lower() == xname:
            score += 12
        score += 5 * len(xtoks & name_tokens(e["name"]))
        score += 4 * len(xtags & set(e["tags"]))
        if e["category"] == x["category"]:
            score += 3
        if e["kind"] == x["kind"]:
            score += 2
        if score <= 2:
            continue
        all_pass = int(bool(e["compat"]) and all(compat_status(e, o) == "pass" for o in OSES))
        scored.append((score, all_pass, e["stars"] or 0, e["name"].lower(), e))
    scored.sort(key=lambda t: (-t[0], -t[1], -t[2], t[3]))
    return [t[4] for t in scored[:limit]]


def search_json(cats, entries, ref_time, compat_doc):
    """Compact JSON used by app.js to search, filter and render cards without embedding all cards in HTML."""
    goose = (compat_doc or {}).get("goose")
    items = []
    for x in entries:
        au = author_of(x)
        comp = {}
        if x["compat"]:
            for o, label in OSES.items():
                r = x["compat"].get(o)
                s = (r or {}).get("status")
                if not s:
                    continue
                tip = f"{label}: {STATUS[s][2]}" + (f" ({r.get('reason')})" if s == "skip" and r.get("reason") else "")
                old = older(r, goose)
                if old:
                    tip += f". Last tested with Goose {old}"
                comp[o] = [s, int(bool(old)), tip]
            if all(v[0] == "skip" for v in comp.values()):
                comp = {}
        rec = {
            "id": x["id"], "n": x["name"], "k": x["kind"], "c": x["category"], "d": x["description"],
            "t": x["tags"], "o": au[1] if au else owner(x), "u": au[0] if au else "",
            "r": int(bool(x["repo"])), "av": int(x["available"]), "ar": int(x["archived"]),
            "s": x["stars"] or 0, "up": (x["last_commit"] or "")[:10], "ag": ago(x["last_commit"], ref_time),
            "cr": (x["created"] or "")[:10], "tg": x["latest_tag"] or "", "lc": x["license"] or "",
            "pu": int(not x["native"]["c"] and not x["native"]["cmake"]),
            "im": (x["import"] or {}).get("line") or "", "in": (x["import"] or {}).get("name") or "",
            "cp": comp,
        }
        items.append(rec)
    doc = {"cats": {c["id"]: c["title"] for c in cats}, "entries": items}
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))


def write_site(out, cats, entries, compat_doc, history_doc, tags_doc, swh_doc, index_text, ref_time, at):
    out = pathlib.Path(out)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ROOT / "web", out / "assets")
    (out / "assets" / "icon.svg").write_text(ICON, encoding="utf-8")
    shutil.copy(ROOT / SOCIAL[0], out / "assets" / SOCIAL[0].rsplit("/", 1)[-1])
    (out / "schema").mkdir()
    for f in (ROOT / "schema").glob("*.json"):
        shutil.copy(f, out / "schema" / f.name)
    w = lambda rel, text: (out / rel).parent.mkdir(parents=True, exist_ok=True) or (out / rel).write_text(text, encoding="utf-8", newline="\n")
    resolve_req, used_by = build_dep_graph(entries)
    authors = collect_authors(entries)
    total_repo_entries = sum(len(g["entries"]) for g in authors)
    tags_by_id = (tags_doc or {}).get("entries", {})
    swh_by_id = (swh_doc or {}).get("entries", {})
    w("index.html", home(cats, entries, ref_time, compat_doc))
    w("index.json", index_text)
    w("search.json", search_json(cats, entries, ref_time, compat_doc))
    w("llms.txt", llms_txt(cats, entries, compat_doc, at))
    w("llms-full.txt", llms_full_txt(cats, entries, compat_doc, at))
    w("feed.xml", feed_new_xml(cats, entries, compat_doc, at))
    w("releases.xml", feed_releases_xml(cats, entries, compat_doc, at))
    w(".nojekyll", "")
    w("compat/index.html", compat_page(cats, entries, compat_doc))
    w("stats/index.html", stats_page(cats, entries, compat_doc, history_doc, authors, used_by))
    w("about/index.html", about_page(entries))
    w("u/index.html", authors_page(authors, total_repo_entries))
    for g in authors:
        w(f"u/{g['slug']}/index.html", author_page(g, cats, ref_time, compat_doc))
    for c in cats:
        if c["count"]:
            w(f"c/{c['id']}/index.html", category_page(c, cats, entries, ref_time, compat_doc))
    for x in entries:
        w(f"p/{x['id']}/index.html", entry_page(x, cats, entries, ref_time, compat_doc, resolve_req, used_by,
                                                tags_by_id.get(x["id"]), swh_by_id.get(x["id"])))
        w(f"badges/{x['id']}.svg", badge_svg(x, compat_doc))
    w("404.html", not_found())
    w("sitemap.xml", sitemap(cats, entries, authors))
    return sum(1 for _ in out.rglob("*.html"))


def llms_txt(cats, entries, compat_doc, at):
    """Concise llmstxt.org index pointing agents to the full catalog, JSON feed and categories."""
    by_kind = {k: sum(1 for x in entries if x["kind"] == k) for k in KINDS}
    summary = ", ".join(f"{by_kind[k]} {KINDS[k][1].lower()}" for k in KINDS if by_kind[k])
    goose = (compat_doc or {}).get("goose")
    tested = f" Build-tested weekly on Linux, macOS and Windows against Goose {goose}." if goose else ""
    sample = next((x["import"]["line"] for x in entries if x["id"] == "kaitk-goose-http" and x["import"] and x["import"]["line"]),
                  'import http from "github.com/kaitk/goose-http@v0.8.4";')
    out = [
        f"# {SITE_NAME}",
        "",
        f"> Searchable community catalog of {len(entries)} libraries, bindings, tools, editor plugins, "
        f"applications, compiler forks and learning resources for the Goose programming language ({UPSTREAM}). "
        f"An index of git URLs, not a package registry: nothing is hosted or mirrored here.{tested}",
        "",
        f"Updated {at}. Contents: {summary}.",
        "",
        "Goose packages are imported directly from git URLs in a program's root `.goose` file, e.g.:",
        f"`{sample}`",
        "If a library requires other packages, Goose requires declaring those imports in the root file too "
        "(listed under `Requires` in `llms-full.txt` and `requires` in `index.json`). Entries with "
        "`license=none` have no license file and may not be legally reused.",
        "",
        "## Primary resources",
        "",
        f"- [Full catalog for LLMs]({SITE}llms-full.txt): every entry with exact import lines, transitive requirements, native dependencies, licenses and OS build status in plain Markdown.",
        f"- [Machine-readable index]({SITE}index.json): complete versioned JSON catalog ({SITE}schema/index.schema.json).",
        f"- [Compatibility matrix]({SITE}compat/): Linux, macOS and Windows build results against the latest Goose release.",
        f"- [Stats & release history]({SITE}stats/): build pass rates and regressions across Goose releases.",
        f"- [Atom feeds]({SITE}feed.xml): new projects (`feed.xml`) and tagged releases (`releases.xml`).",
        f"- [Web search]({SITE}): interactive filterable directory.",
        f"- [About the index]({SITE}about/): methodology, update schedule and licensing (code MIT, data CC0).",
        "",
        "## Categories",
        "",
    ]
    for c in cats:
        if c["count"]:
            noun = "entry" if c["count"] == 1 else "entries"
            out.append(f"- [{c['title']}]({SITE}c/{c['id']}/): {c['scope']} ({c['count']} {noun})")
    out += [
        "",
        "## Optional",
        "",
        f"- [Authors directory]({SITE}u/): browse projects grouped by repository author.",
        f"- [Contributing guide]({CONTRIBUTE}): how to add, fix or remove an entry via `packages/<id>.toml`.",
        f"- [Index JSON format]({SOURCE}/blob/main/docs/index-json.md): field reference and versioning guarantees.",
        f"- [Source repository]({SOURCE}): scripts, schemas and `packages/*.toml` source files.",
        f"- [Discovery log]({SOURCE}/blob/main/discovery/candidates.csv): inclusion and exclusion record.",
        "",
    ]
    return "\n".join(out)


def llms_full_txt(cats, entries, compat_doc, at):
    """Complete plain-text catalog optimized for LLM context windows."""
    goose = (compat_doc or {}).get("goose")
    out = [
        f"# {SITE_NAME}: Full Catalog",
        "",
        f"> Complete plain-text catalog of {len(entries)} projects for the Goose programming language ({UPSTREAM}).",
        "",
        f"Updated: {at}" + (f" | Compat target: Goose {goose}" if goose else "")
        + f" | Summary: {SITE}llms.txt | JSON: {SITE}index.json",
        "",
        "How to read entries:",
        "- Paste `Import:` into the program's root `.goose` file; also add any `Requires:` imports.",
        "- `Compat:` reports Linux, macOS and Windows build status (`pass` builds and links, `check` typechecks "
        "only, `fail` fails to fetch/typecheck, `skip` not built; a version in parentheses means an earlier Goose release).",
        "- Avoid recommending entries marked `[unavailable]` or `License: none`.",
    ]
    for c in cats:
        if not c["count"]:
            continue
        out += ["", f"## {c['title']}", "", f"_{c['scope']}_", ""]
        for x in entries:
            if x["category"] != c["id"]:
                continue
            flags = []
            if not x["available"]:
                flags.append("unavailable")
            if x["archived"]:
                flags.append("archived")
            flag_str = " " + " ".join(f"[{f}]" for f in flags) if flags else ""
            out.append(f"- **{x['name']}** (`{x['id']}`, {x['kind']}){flag_str} | {x['url']}")
            imp = x["import"]
            if imp:
                if imp["line"]:
                    imp_line = f"  Import: `{imp['line']}`"
                    if not imp["pinned"]:
                        imp_line += " (unpinned branch)"
                elif imp["subdir"]:
                    leaf = imp["subdir"].rsplit("/", 1)[-1]
                    imp_line = f'  Import: copy `{imp["subdir"]}/` from repo and `import {imp["name"]} from "./{leaf}";`'
                else:
                    imp_line = "  Import: unavailable"
                if imp["modules"]:
                    imp_line += " | Modules: " + ", ".join(imp["modules"])
                out.append(imp_line)
            if x["requires"]:
                reqs = ", ".join(f'`import {q["name"]} from "{q["source"]}";`' for q in x["requires"])
                out.append(f"  Requires: {reqs}")
            nat = x["native"]
            needs = []
            if nat["c"]:
                needs.append("C compiler")
            if nat["cmake"]:
                needs.append("CMake")
            for o in OSES:
                if nat["system_libs"][o]:
                    needs.append(f"{o}: {', '.join(nat['system_libs'][o])}")
            if nat["tools"]:
                needs.append("tools: " + ", ".join(nat["tools"]))
            if needs:
                out.append("  Needs: " + "; ".join(needs))
            facts = []
            if x["compat"]:
                parts = []
                for o in OSES:
                    r = x["compat"].get(o)
                    if r and r.get("status"):
                        old = older(r, goose)
                        parts.append(f"{o}={r['status']}" + (f" ({old})" if old else ""))
                if parts and not all(p.endswith("=skip") for p in parts):
                    facts.append("Compat: " + ", ".join(parts))
            if x["license"]:
                facts.append("License: " + ("none (do not reuse)" if x["license"] == "none" else x["license"]))
            if x["stars"]:
                facts.append(f"Stars: {x['stars']}")
            if x["latest_tag"]:
                facts.append(f"Tag: {x['latest_tag']}")
            if x["last_commit"]:
                facts.append(f"Updated: {x['last_commit'][:10]}")
            if x["platforms"]:
                facts.append("Platforms claimed: " + ", ".join(x["platforms"]))
            if facts:
                out.append("  " + " | ".join(facts))
            if x["tags"]:
                out.append("  Tags: " + ", ".join(x["tags"]))
            if x["upstream_fork"]:
                out.append("  Adds: " + x["upstream_fork"])
            out.append("  " + x["description"])
    out.append("")
    return "\n".join(out)


def sitemap(cats, entries, authors):
    """Every page worth indexing. No lastmod: stars and dates on every page change daily, so it would
    say everything changed every day, and search engines learn to ignore such a sitemap."""
    paths = (["", "compat/", "stats/", "about/", "u/"]
             + [f"u/{g['slug']}/" for g in authors]
             + [f"c/{c['id']}/" for c in cats if c["count"]]
             + [f"p/{x['id']}/" for x in entries])
    urls = "".join(f"<url><loc>{esc(SITE + p)}</loc></url>\n" for p in paths)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", help="also write the static site to this directory")
    a = ap.parse_args()
    cats, entries, meta_doc, compat_doc, history_doc, tags_doc, swh_doc = load()
    ref_time = now_utc()
    # from the data, not the clock, so a rebuild with no new data changes nothing
    stamps = [s for s in (meta_doc.get("fetched_at"), (compat_doc or {}).get("ran_at")) if s]
    at = max(stamps) if stamps else ref_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    index_text = write_index(cats, entries, meta_doc, compat_doc, at)
    write_readme(cats, entries, compat_doc, at, ref_time)
    msg = f"{len(entries)} entries: README.md, index.json"
    if a.site:
        msg += f", {write_site(a.site, cats, entries, compat_doc, history_doc, tags_doc, swh_doc, index_text, ref_time, at)} pages in {a.site}"
    print(msg)


if __name__ == "__main__":
    main()
