"""Have a language model judge the scout's candidates and write the entries it is sure of.

    python scripts/judge.py scout.json [--write] [--record] [--out judged.json]
                            [--pr-body pr.md] [--issue-body issue.md] [--run-url URL]
    python scripts/judge.py --repos owner/a,owner/b [--model M] [--out judged.json]

For each candidate it gathers evidence (the repository's facts, README and up to three Goose files),
sends it with the instructions in scripts/judge_prompt.md to a model on OpenRouter, and checks the
answer: the entry must pass schema/entry.schema.json and must not copy the GitHub description. An
answer that fails is sent back once with the problems; one that is still wrong, unsure or of low
confidence goes to a stronger model. Then:

- include (high or medium confidence): with --write, packages/<id>.toml is written;
- exclude: with --record, discovery/scouted.json records the reason, so it is not reported again;
- anything else stays "review" in discovery/scouted.json and is listed for a person.

Environment: OPENROUTER_API_KEY (required), JUDGE_MODEL (default anthropic/claude-haiku-5.5),
JUDGE_ESCALATE_MODEL (default deepseek/deepseek-v4.1-flash-1017, "" to never escalate),
JUDGE_EFFORT (reasoning effort, default medium), JUDGE_BUDGET_USD (default 1: stop calling past it).

The models were chosen on 2026-12-01 by judging 86 repositories whose answer was known (the hand
decisions in discovery/candidates.csv and entries of the index): Haiku 5.5 made one real mistake, said
"unsure" twice, wrote no broken entry and was the cheapest; DeepSeek V4.1 Flash 1017, from another
vendor, got both of its doubtful cases right.
"""

import argparse
import concurrent.futures as cf
import datetime
import json
import os
import pathlib
import re
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request

import jsonschema

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import ghapi  # noqa: E402
import verify  # noqa: E402
from entries import ROOT, load_entries  # noqa: E402
from triage import goose_sidecars  # noqa: E402
from validate import shingles  # noqa: E402

API = "https://openrouter.ai/api/v1/chat/completions"
PROMPT = pathlib.Path(__file__).with_name("judge_prompt.md")
STATE = ROOT / "discovery" / "scouted.json"
MODEL = os.environ.get("JUDGE_MODEL") or "anthropic/claude-haiku-5.5"
ESCALATE = os.environ.get("JUDGE_ESCALATE_MODEL", "deepseek/deepseek-v4.1-flash-1017")
EFFORT = os.environ.get("JUDGE_EFFORT") or "medium"
BUDGET = float(os.environ.get("JUDGE_BUDGET_USD") or 1)
EXAMPLES = ["kaitk-goose-http", "clintecker-goose-date", "kaitk-goose-sqlite", "a55uka-zed-goose",
            "rx-bob-goosefmt", "aguspiza-raytracing-goose", "binji-goose", "flisk-goose-101"]
GENERIC_TAGS = {"goose", "goose-lang", "goose-language", "gooselang", "library", "lib", "programming-language",
                "language", "programming"}
# every build has these; schema: native.tools lists the programs "besides git, cmake and a C compiler"
BASE_TOOLS = {"goose", "git", "cmake", "make", "gcc", "clang", "cc", "tcc", "msvc", "cl", "cl.exe", "c compiler"}
README_CHARS, FILE_CHARS, FILES = 8000, 5000, 3

KINDS = ["package", "binding", "tool", "editor", "app", "fork", "learning-resource"]
EXCLUDE_KINDS = ["none", "namesake", "no-goose-code", "too-little-code", "incidental", "mirror-or-copy",
                 "fork-without-changes", "other-language", "not-a-project"]
# exclusions that can stop being true; scout.py looks at them again after a few weeks
RECHECK_PREFIX = "model: too-little-code"


def answer_schema(categories):
    s = {"type": "string"}
    arr = {"type": "array", "items": s}
    entry = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "name": s, "kind": {"type": "string", "enum": KINDS},
            "category": {"type": "string", "enum": categories},
            "tags": arr, "description": s,
            "platforms": {"type": "array", "items": {"type": "string", "enum": ["linux", "macos", "windows"]}},
            "import_name": s, "import_subdir": s, "import_modules": arr, "upstream_fork": s,
            "system_libs_linux": arr, "system_libs_macos": arr, "system_libs_windows": arr, "tools": arr,
            "compat_skip": s,
        },
    }
    entry["required"] = list(entry["properties"])
    top = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "evidence_summary": s,
            "is_goose_language": {"type": "boolean"},
            "verdict": {"type": "string", "enum": ["include", "exclude", "unsure"]},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "exclude_kind": {"type": "string", "enum": EXCLUDE_KINDS},
            "reasoning": s,
            "entry": entry,
        },
    }
    top["required"] = list(top["properties"])
    return top


# ---- the instructions ----------------------------------------------------------------------------

def load_categories():
    with (ROOT / "schema" / "categories.toml").open("rb") as f:
        return tomllib.load(f)["category"]


def toml_entry(e):
    """An entry as the TOML the repository's files use. JSON strings are valid TOML basic strings."""
    q = lambda v: json.dumps(v, ensure_ascii=False)  # noqa: E731
    lines = [f"id = {q(e['id'])}", f"name = {q(e['name'])}", f"kind = {q(e['kind'])}",
             f"category = {q(e['category'])}", f"tags = {q(e['tags'])}"]
    for k in ("repo", "url"):
        if k in e:
            lines.append(f"{k} = {q(e[k])}")
    lines += [f"description = {q(e['description'])}", f"platforms = {q(e['platforms'])}"]
    for k in ("upstream_fork", "license_override"):
        if k in e:
            lines.append(f"{k} = {q(e[k])}")
    if "import" in e:
        lines += ["", "[import]"] + [f"{k} = {q(v)}" for k, v in e["import"].items()]
    n = e["native"]
    lines += ["", "[native]", f"c = {str(n['c']).lower()}", f"cmake = {str(n['cmake']).lower()}"]
    for os_, libs in n.get("system_libs", {}).items():
        lines.append(f"system_libs.{os_} = {q(libs)}")
    if "tools" in n:
        lines.append(f"tools = {q(n['tools'])}")
    if "compat" in e:
        lines += ["", "[compat]"] + [f"{k} = {q(v)}" for k, v in e["compat"].items()]
    return "\n".join(lines) + "\n"


def system_prompt(exclude_ids=()):
    entries = load_entries()
    kinds = json.loads((ROOT / "schema" / "entry.schema.json").read_text(encoding="utf-8"))
    kind_text = kinds["properties"]["kind"]["description"]
    kind_lines = "\n".join(f"  - {part.strip()}" for part in re.split(r"(?<=\.)\s+(?=[a-z-]+:)", kind_text))
    cats = "\n".join(f"- `{c['id']}`: {c['title']}. {c['scope']}" for c in load_categories())
    examples = []
    for id_ in EXAMPLES:
        if id_ in entries and id_ not in exclude_ids:
            examples.append(f"```toml\n{toml_entry(entries[id_][1]).strip()}\n```")
    counts = {}
    for id_, (_, e) in entries.items():
        if id_ not in exclude_ids:
            for t in e.get("tags", []):
                counts[t] = counts.get(t, 0) + 1
    tags = ", ".join(t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:200])
    text = PROMPT.read_text(encoding="utf-8")
    for k, v in (("KINDS", kind_lines), ("CATEGORIES", cats), ("EXAMPLES", "\n\n".join(examples)), ("TAGS", tags)):
        text = text.replace("{{" + k + "}}", v)
    return text


# ---- the evidence --------------------------------------------------------------------------------

SOURCE_NAMES = (("repo-search", "repository name or description search"), ("topic", "GitHub topic"),
                ("code-search", "code search for Goose syntax"), ("fork-of", "fork of aardappel/goose"),
                ("upstream", "a link in the Goose repository's issues or discussions"),
                ("readme-of", "a link in another Goose project's README"))


def found_by_text(sources):
    return "; ".join(n for p, n in SOURCE_NAMES if any(s.startswith(p) for s in sources)) or "repository search"


def pick_files(paths, repo):
    """The root module, a main, then the shallowest non-test files."""
    stem = re.sub(r"^goose[-_]?|[-_]?goose$", "", repo.lower()) or repo.lower()

    def key(p):
        name = p.rsplit("/", 1)[-1][:-len(".goose")].lower()
        aside = bool(re.search(r"(^|/)(tests?|examples?|bench\w*|samples?|vendor|third_party)/", p, re.I))
        return (0 if p.count("/") == 0 and name in (stem, repo.lower(), "main") else 1, aside, p.count("/"), len(p))

    return sorted(paths, key=key)[:FILES]


def gather(names, forks=None, signals=None):
    """{name: signals with 'files' added}. Reads what verify.py reads, plus fuller Goose files."""
    forks = dict(forks or {})
    sig = dict(signals or {})
    todo = [n for n in names if n not in sig]
    if todo:
        sig.update(verify.run(todo, forks))
    for n in names:
        s = sig.get(n) or {}
        m = s.get("meta") or {}
        if "fork_of_goose" in s and not s["fork_of_goose"] and m:
            import scout  # noqa: E402  (scout imports discover, which is heavy; only needed here)
            br = (m.get("defaultBranchRef") or {}).get("name") or "master"
            s["fork_of_goose"] = scout.fork_detail(m["nameWithOwner"], br)

    def files(n):
        s = sig.get(n) or {}
        m = s.get("meta") or {}
        br = (m.get("defaultBranchRef") or {}).get("name")
        if not br or s.get("files") is not None:
            return
        full, out = m["nameWithOwner"], {}
        for p in pick_files(s.get("goose_paths", []), full.split("/", 1)[1]):
            out[p] = (verify.raw_file(full, p, br) or "")[:FILE_CHARS]
        if s.get("has_package_json") and not s.get("n_goose"):
            out["package.json"] = (verify.raw_file(full, "package.json", br) or "")[:2500]
        s["files"] = out

    with cf.ThreadPoolExecutor(6) as ex:
        list(ex.map(files, names))
    return sig


def evidence(s, sources=()):
    m = s.get("meta") or {}
    full = m.get("nameWithOwner", "?")
    topics = [t["topic"]["name"] for t in (m.get("repositoryTopics") or {}).get("nodes", [])]
    out = [f"Repository: {full} (https://github.com/{full})",
           f"GitHub description: {m.get('description') or '(none)'}",
           f"Homepage: {m.get('homepageUrl') or '(none)'}",
           f"Topics: {', '.join(topics) or '(none)'}",
           f"Stars: {m.get('stargazerCount')}; created {(m.get('createdAt') or '')[:10]}; last push "
           f"{(m.get('pushedAt') or '')[:10]}; license: {(m.get('licenseInfo') or {}).get('spdxId') or 'none detected'}; "
           f"archived: {'yes' if m.get('isArchived') else 'no'}; mirror: {'yes' if m.get('isMirror') else 'no'}",
           f"Fork of: {(m.get('parent') or {}).get('nameWithOwner') or '(not a fork)'}",
           f"Found by: {found_by_text(sources)}"]
    if s.get("error"):
        out.append(f"Could not be read: {s['error']}")
    fork = s.get("fork_of_goose")
    if fork is not None:
        commits = fork.get("recent_commits") or []
        out.append(f"This is a fork of aardappel/goose, the Goose compiler. Commits ahead of upstream on its "
                   f"default branch: {fork.get('ahead_by')}. Its newest commits of its own:")
        out += [f"  - {c}" for c in commits[-15:]] or ["  (none listed)"]
    else:
        top = [e["name"] + ("/" if e["type"] == "tree" else "") for e in ((m.get("top") or {}).get("entries") or [])]
        out.append(f"Top-level entries: {', '.join(top[:60]) or '(none)'}")
        out.append(f"Files: {s.get('n_files', 0)}{' (listing truncated by GitHub)' if s.get('truncated_tree') else ''}; "
                   f".goose: {s.get('n_goose', 0)}; .c/.h: {s.get('c_files', 0)}; .sql: {s.get('sql_migrations', 0)}; "
                   f"CMakeLists.txt: {'yes' if s.get('has_cmakelists') else 'no'}; package.json: "
                   f"{'yes' if s.get('has_package_json') else 'no'}; Cargo.toml: {'yes' if s.get('has_cargo') else 'no'}; "
                   f"go.mod: {'yes' if s.get('has_go_mod') else 'no'}")
        gp = s.get("goose_paths", [])
        if gp:
            out.append(".goose files: " + ", ".join(gp[:80]) + (f", ... and {len(gp) - 80} more" if len(gp) > 80 else ""))
        side = goose_sidecars(s)
        if side:
            out.append(".build sidecars beside .goose files:")
            for p, kv in list(side.items())[:6]:
                out.append(f"  {p}: " + "; ".join(f"{k} = {v[:120]}" for k, v in kv.items()))
        for c in s.get("goose_checked", []):
            out.append(f"Automatic syntax check of {c['path']}: {'reads as' if c['goose'] else 'does NOT read as'} "
                       f"the Goose language ({c['strong']} strong, {c['weak']} weak signals)")
    body = ["<repository>", *out, ""]
    readme = (s.get("readme_head") or "")[:README_CHARS]
    body += ["<readme>", readme or "(no README)", "</readme>"]
    for p, text in (s.get("files") or {}).items():
        body += [f'<file path="{p}">', text or "(could not be read)", "</file>"]
    body.append("</repository>")
    return "\n".join(body)


# ---- the model -----------------------------------------------------------------------------------

class Spend:
    def __init__(self):
        self.usd, self.calls, self.lock = 0.0, 0, threading.Lock()

    def add(self, usd):
        with self.lock:
            self.usd += usd or 0.0
            self.calls += 1

    def over(self):
        return self.usd >= BUDGET


SPEND = Spend()


def call(model, messages, schema, effort=EFFORT):
    """One chat completion with a strict JSON answer. Returns (answer dict or None, raw text, info)."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("OPENROUTER_API_KEY is not set")
    body = {
        "model": model, "messages": messages, "max_tokens": 16000,
        "response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "strict": True, "schema": schema}},
        "reasoning": {"effort": effort},
        "provider": {"require_parameters": True},
        "usage": {"include": True},
    }
    data = json.dumps(body).encode()
    t0, last = time.time(), ""
    for attempt in range(5):
        req = urllib.request.Request(API, data=data, headers={"Authorization": f"Bearer {key}",
                                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                res = json.loads(r.read())
            break
        except urllib.error.HTTPError as ex:
            last = f"HTTP {ex.code}: {ex.read()[:300]!r}"
            if ex.code in (408, 429, 500, 502, 503, 504, 524):
                time.sleep(10 * (attempt + 1))
                continue
            return None, "", {"error": last, "model": model, "seconds": time.time() - t0, "usd": 0}
        except (urllib.error.URLError, TimeoutError, ConnectionError) as ex:
            last = str(ex)
            time.sleep(10 * (attempt + 1))
    else:
        return None, "", {"error": f"gave up: {last}", "model": model, "seconds": time.time() - t0, "usd": 0}
    usage = res.get("usage") or {}
    usd = usage.get("cost") or 0.0
    SPEND.add(usd)
    info = {"model": res.get("model", model), "usd": usd, "seconds": round(time.time() - t0, 1),
            "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
            "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens")}
    if res.get("error"):
        info["error"] = str(res["error"])[:300]
        return None, "", info
    text = ((res.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    try:
        return json.loads(raw), text, info
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            return (json.loads(m.group(0)) if m else None), text, info
        except ValueError:
            return None, text, info


# ---- checking an answer --------------------------------------------------------------------------

ENTRY_SCHEMA = None


def entry_id(full):
    return re.sub(r"[^a-z0-9]+", "-", full.lower()).strip("-")


def clean_tags(tags):
    out = []
    for t in tags or []:
        t = re.sub(r"[^a-z0-9+.-]+", "-", str(t).strip().lower()).strip("-")
        if t and t not in GENERIC_TAGS and re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,29}", t) and t not in out:
            out.append(t)
    return out[:10]


def build_entry(a, s):
    """The entry file the answer describes, with the facts the scripts know put in by the scripts."""
    m = s["meta"]
    full = m["nameWithOwner"]
    x = a.get("entry") or {}
    e = {"id": entry_id(full), "name": (x.get("name") or full.split("/", 1)[1]).strip()[:60],
         "kind": x.get("kind"), "category": x.get("category"), "tags": clean_tags(x.get("tags")),
         "repo": f"https://github.com/{full}", "description": re.sub(r"\s+", " ", x.get("description") or "").strip(),
         "platforms": [p for p in ["linux", "macos", "windows"] if p in (x.get("platforms") or [])]}
    if e["kind"] == "fork":
        e["upstream_fork"] = (x.get("upstream_fork") or "").strip()[:200]
    if e["kind"] in ("package", "binding"):
        imp = {"name": (x.get("import_name") or "").strip()}
        if (x.get("import_subdir") or "").strip():
            imp["subdir"] = x["import_subdir"].strip().strip("/")
        if x.get("import_modules"):
            imp["modules"] = [str(v).strip() for v in x["import_modules"] if str(v).strip()]
        e["import"] = imp
    keys = {k for kv in goose_sidecars(s).values() for k in kv}
    native = {"c": any(k.startswith("c_sources") for k in keys), "cmake": any(k.startswith("cmake_target") for k in keys)}
    libs = {os_: sorted({str(v).strip() for v in x.get(f"system_libs_{os_}") or [] if str(v).strip()})
            for os_ in ("linux", "macos", "windows")}
    if any(libs.values()):
        native["system_libs"] = {k: v for k, v in libs.items() if v}
    tools = sorted({str(v).strip() for v in x.get("tools") or [] if str(v).strip().lower() not in BASE_TOOLS})
    if tools:
        native["tools"] = tools
    e["native"] = native
    if (x.get("compat_skip") or "").strip():
        e["compat"] = {"skip": x["compat_skip"].strip()[:200]}
    return e


def problems(a, s, e):
    global ENTRY_SCHEMA
    if ENTRY_SCHEMA is None:
        ENTRY_SCHEMA = jsonschema.Draft202012Validator(
            json.loads((ROOT / "schema" / "entry.schema.json").read_text(encoding="utf-8")))
    out = [f"entry.{'/'.join(map(str, err.absolute_path)) or '(top)'}: {err.message}"
           for err in ENTRY_SCHEMA.iter_errors(e)]
    m = s["meta"]
    for label, text in (("GitHub description", m.get("description")), ("README", s.get("readme_head"))):
        copied = shingles(e["description"]) & shingles(text)
        if copied:
            out.append(f"entry.description shares six or more words in a row with the {label} "
                       f"({sorted(copied)[0]!r}...): rewrite it in your own words")
    if not 60 <= len(e["description"]) <= 250:
        out.append(f"entry.description is {len(e['description'])} characters; write 60 to 250")
    if len(e["tags"]) < 1:
        out.append("entry.tags: give 2 to 7 specific tags")
    if e["kind"] in ("package", "binding") and not e.get("import", {}).get("name"):
        out.append("entry.import_name is required for a package or binding")
    if a.get("verdict") == "exclude" and a.get("exclude_kind") == "none":
        out.append("exclude_kind must name the reason for an exclude")
    try:
        if tomllib.loads(toml_entry(e)) != e:
            out.append("internal: the entry does not survive a TOML round trip")
    except tomllib.TOMLDecodeError as ex:
        out.append(f"internal: TOML error {ex}")
    return out


def judge(s, sources, system, schema, models):
    """Ask the first model, retry once with the problems, escalate to the next. Returns a result dict."""
    full = s["meta"]["nameWithOwner"]
    user = ("Judge this candidate repository and write its entry. Answer with the JSON object only.\n\n"
            + evidence(s, sources))
    tried = []
    final = None
    for model in [m for m in models if m]:
        if SPEND.over():
            tried.append({"model": model, "error": f"budget of ${BUDGET} reached"})
            break
        msgs = [{"role": "system", "content": [{"type": "text", "text": system,
                                                "cache_control": {"type": "ephemeral"}}]},
                {"role": "user", "content": user}]
        for attempt in range(2):
            a, text, info = call(model, msgs, schema)
            step = {**info, "attempt": attempt + 1}
            tried.append(step)
            if a is None:
                step["problems"] = [info.get("error") or "the answer was not valid JSON"]
                if attempt == 0:
                    continue
                break
            e = build_entry(a, s)
            probs = problems(a, s, e) if a.get("verdict") == "include" else []
            step["problems"] = probs
            final = {"answer": a, "entry": e, "problems": probs, "model": model}
            if not probs:
                break
            msgs = msgs + [{"role": "assistant", "content": text},
                           {"role": "user", "content": "Your entry has these problems:\n- " + "\n- ".join(probs)
                            + "\nFix them and answer again with the whole JSON object."}]
        if final and not final["problems"] and final["answer"].get("confidence") != "low" \
                and final["answer"].get("verdict") != "unsure":
            break
    r = {"repo": full, "id": entry_id(full), "tried": tried, "usd": round(sum(t.get("usd") or 0 for t in tried), 5)}
    if not final:
        r.update(decision="review", verdict="unsure", confidence="low", exclude_kind="none",
                 reasoning="No usable answer from the model: " + "; ".join(
                     p for t in tried for p in t.get("problems", []))[:400], entry=None, model=None)
        return r
    a = final["answer"]
    r.update(verdict=a.get("verdict"), confidence=a.get("confidence"), exclude_kind=a.get("exclude_kind"),
             reasoning=a.get("reasoning", ""), evidence_summary=a.get("evidence_summary", ""),
             is_goose_language=a.get("is_goose_language"), entry=final["entry"], problems=final["problems"],
             model=final["model"])
    if a.get("verdict") == "include" and a.get("confidence") in ("high", "medium") and not final["problems"]:
        r["decision"] = "include"
    elif a.get("verdict") == "exclude" and a.get("confidence") in ("high", "medium"):
        r["decision"] = "exclude"
    else:
        r["decision"] = "review"
    return r


def run(signals, sources, models, exclude_ids=(), workers=4):
    system = system_prompt(exclude_ids)
    schema = answer_schema([c["id"] for c in load_categories()])
    out = {}

    def one(n):
        s = signals.get(n) or {}
        if not s.get("meta"):
            return n, {"repo": n, "id": entry_id(n), "decision": "review", "verdict": "unsure", "confidence": "low",
                       "exclude_kind": "none", "reasoning": f"could not be read: {s.get('error')}", "entry": None,
                       "tried": [], "usd": 0, "model": None}
        return n, judge(s, sources.get(n, []), system, schema, models)

    with cf.ThreadPoolExecutor(workers) as ex:
        for i, (n, r) in enumerate(ex.map(one, list(signals))):
            out[n] = r
            print(f"  [{i + 1}/{len(signals)}] {n}: {r['decision']} ({r.get('verdict')}, {r.get('confidence')}, "
                  f"{r.get('model')}) ${r['usd']:.4f}", flush=True)
    return out


# ---- the reports ---------------------------------------------------------------------------------

def plain(text, limit=600):
    """Model text, which may echo a stranger's README, made inert in markdown: no mentions, links or HTML."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:limit]
    text = text.replace("<", "&lt;").replace(">", "&gt;").replace("[", "\\[").replace("]", "\\]")
    text = re.sub(r"@(?=\w)", "@​", text)
    return re.sub(r"#(?=\d)", "#​", text)


# GitHub refuses a pull request or issue body over 65536 characters; the workflow adds a line or two
BODY_LIMIT = 60000


def fit(parts, budget):
    """The leading parts that fit in budget characters, and how many did not."""
    kept, used = [], 0
    for i, part in enumerate(parts):
        if used + len(part) + 1 > budget:
            return kept, len(parts) - i
        kept.append(part)
        used += len(part) + 1
    return kept, 0


def pr_body(results, run_url):
    inc = [r for r in results if r["decision"] == "include"]
    cost = sum(r["usd"] for r in results)
    head = [f"{len(inc)} {'entry' if len(inc) == 1 else 'entries'} found by the weekly scout and judged to be Goose "
            f"projects by `{MODEL}`" + (f" (doubtful cases re-judged by `{ESCALATE}`)" if ESCALATE else "") + ".",
            "",
            "`validate.py` passed in the scout run. The scout merges this itself unless the repository variable "
            "`SCOUT_REVIEW` is `true`; to fix a description or a category, or to drop an entry, edit or delete "
            "`packages/<id>.toml` on main. The build test runs after the merge.",
            "", f"Cost of this run: ${cost:.3f}." + (f" [Run]({run_url})" if run_url else ""), "",
            "| Entry | Kind | Category | Confidence | Model |", "|---|---|---|---|---|"]
    for r in inc:
        e = r["entry"]
        head.append(f"| [{r['repo']}](https://github.com/{r['repo']}) | {e['kind']} | {e['category']} | "
                    f"{r['confidence']} | `{r['model']}` |")
    text = "\n".join(head)
    notes = [f"\n### {r['repo']}\n\n**Evidence:** {plain(r.get('evidence_summary'))}\n\n"
             f"**Reasoning:** {plain(r.get('reasoning'))}" for r in inc]
    kept, dropped = fit(notes, BODY_LIMIT - len(text) - 300)
    out = [text] + kept
    if dropped:
        out.append(f"\n_{dropped} more left out to stay under GitHub's size limit: every model's reasoning is in "
                   f"`judged.json` in the run's artifacts._")
    return "\n".join(out)[:BODY_LIMIT] + "\n"


def issue_body(results, records, run_url, since):
    review = [r for r in results if r["decision"] == "review"]
    excl = [r for r in results if r["decision"] == "exclude"]
    inc = [r for r in results if r["decision"] == "include"]
    head = [f"The scout found {len(results)} candidates since {since}. A model judged them: "
            f"{len(inc)} added through a pull request, {len(review)} left for a person below, "
            f"{len(excl)} excluded (listed at the end, in case it got one wrong).", ""]
    tail = [f"[Run]({run_url}) · cost ${sum(r['usd'] for r in results):.3f}"] if run_url else []
    budget = BODY_LIMIT - len("\n".join(head + tail)) - 600
    out = list(head)
    if review:
        out += ["## To judge", "",
                "For each one that belongs, add the draft as `packages/<id>.toml` (check every field) in a pull "
                "request. Do nothing for one that does not: it will not be reported again.", ""]
        blocks = []
        for r in review:
            rec = records.get(r["repo"].lower(), {})
            lines = [f"- [ ] **[{r['repo']}](https://github.com/{r['repo']})** · ★{rec.get('stars')} · "
                     f"model: {r.get('verdict')} ({r.get('confidence')})",
                     f"  {plain(r.get('reasoning'), 400)}"]
            if r.get("entry"):
                lines += ["  <details><summary>Draft entry</summary>", "", "~~~~toml",
                          toml_entry(r["entry"]).replace("~~~~", "~ ~ ~ ~").strip(), "~~~~", "", "  </details>"]
            blocks.append("\n".join(lines))
        kept, dropped = fit(blocks, budget)
        budget -= sum(len(b) + 1 for b in kept)
        out += kept
        if dropped:
            out += ["", f"_{dropped} more to judge did not fit here: they are in `judged.json` in the run's "
                        f"artifacts, with decision `review`._"]
    if excl:
        lines = [f"- [{r['repo']}](https://github.com/{r['repo']}) · {r.get('exclude_kind')} · "
                 f"{plain(r.get('reasoning'), 220)}" for r in excl]
        kept, dropped = fit(lines, max(budget, 0))
        out += ["", f"<details><summary>Excluded by the model ({len(excl)})</summary>", ""] + kept
        if dropped:
            out.append(f"- _and {dropped} more, in `judged.json` in the run's artifacts_")
        out += ["", "</details>"]
    if tail:
        out += [""] + tail
    return "\n".join(out)[:BODY_LIMIT] + "\n"


# ---- main ----------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Have a model judge the scout's candidates.")
    ap.add_argument("scout_json", nargs="?", help="the --json output of scout.py")
    ap.add_argument("--repos", help="judge these owner/name repositories instead")
    ap.add_argument("--model", action="append", help="model(s) to ask in order; default JUDGE_MODEL then JUDGE_ESCALATE_MODEL")
    ap.add_argument("--write", action="store_true", help="write packages/<id>.toml for each include")
    ap.add_argument("--record", action="store_true", help="record the decisions in discovery/scouted.json")
    ap.add_argument("--out", help="write every result as JSON here")
    ap.add_argument("--pr-body"), ap.add_argument("--issue-body"), ap.add_argument("--run-url", default="")
    a = ap.parse_args()
    models = a.model or [MODEL, ESCALATE]

    records, sources, since = {}, {}, ""
    if a.scout_json:
        doc = json.loads(pathlib.Path(a.scout_json).read_text(encoding="utf-8"))
        since = doc.get("since", "")
        for r in doc["candidates"]:
            records[r["repo"].lower()] = r
            sources[r["repo"]] = r.get("found_by", [])
        names = [r["repo"] for r in doc["candidates"]]
        signals = {r["repo"]: r["signals"] for r in doc["candidates"] if r.get("signals")}
    elif a.repos:
        names = [n.strip() for n in a.repos.split(",") if n.strip()]
        signals = {}
    else:
        ap.error("give a scout JSON file or --repos")
    if not names:
        print("nothing to judge")
        return
    print(f"gathering evidence for {len(names)} repositories", flush=True)
    signals = gather(names, signals=signals)
    results = list(run({n: signals.get(n) for n in names}, sources, models).values())
    print(f"spent ${SPEND.usd:.4f} in {SPEND.calls} calls", flush=True)

    existing = set(load_entries())
    included = []
    for r in results:
        if r["decision"] == "include" and r["id"] in existing:
            r["decision"] = "exclude"
            r["exclude_kind"], r["reasoning"] = "none", "already in the index"
        if r["decision"] == "include":
            included.append(r["id"])
            if a.write:
                (ROOT / "packages" / f"{r['id']}.toml").write_text(toml_entry(r["entry"]), encoding="utf-8")
    if a.record and STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf-8"))
        stamp = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        for r in results:
            key = r["repo"].lower()
            rec = {"name": r["repo"], "checked": stamp, "model": r.get("model")}
            if r["decision"] == "include":
                rec["decision"] = "proposed"
            elif r["decision"] == "exclude":
                rec.update(decision="excluded", reason=f"model: {r.get('exclude_kind')}: {r.get('reasoning', '')}"[:300])
            else:
                rec["decision"] = "review"
            state["repos"][key] = rec
        state["repos"] = dict(sorted(state["repos"].items()))
        STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    if a.out:
        pathlib.Path(a.out).write_text(json.dumps(results, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    if a.pr_body and included:
        pathlib.Path(a.pr_body).write_text(pr_body(results, a.run_url), encoding="utf-8")
    review = [r for r in results if r["decision"] != "include"]
    if a.issue_body and review:
        pathlib.Path(a.issue_body).write_text(issue_body(results, records, a.run_url, since), encoding="utf-8")
    counts = {d: sum(1 for r in results if r["decision"] == d) for d in ("include", "review", "exclude")}
    print(f"include {counts['include']}, review {counts['review']}, exclude {counts['exclude']}")
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"included={','.join(included)}\nn_included={len(included)}\nn_review={counts['review']}\n"
                    f"n_excluded={counts['exclude']}\nissue={'1' if a.issue_body and review else ''}\n"
                    f"cost={SPEND.usd:.3f}\n")


if __name__ == "__main__":
    main()
