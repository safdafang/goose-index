# Discovery

How the first version of the index was assembled, and how to look for new projects.

`candidates.csv` is the record: every repository considered, whether it was included, why, the evidence
read from its files, and how it was found. Columns: `url, decision, why, evidence, found_by`.

## The pipeline

1. **`scripts/discover.py`** collects candidates into `discovery/raw/collected.json` from:
   - GitHub repository search (names, descriptions, READMEs mentioning `aardappel/goose`) and topic search;
   - GitHub code search for Goose syntax in `.goose` files, rerun with size bands and with the biggest
     repositories excluded, because code search stops at 1,000 files per query;
   - every fork of `aardappel/goose`, with how many commits each is ahead;
   - the upstream issues, comments, pull requests, discussions and docs, for every GitHub link in them;
   - a hand-made seed list.
2. **`scripts/verify.py`** reads each candidate: metadata, file tree, the first `.goose` files (scored for
   Goose syntax, never judged by name), every `.build` sidecar, and the README's links. `--snowball N`
   follows the links in the READMEs of verified Goose projects for N rounds.
3. **`scripts/triage.py`** drops the mechanical cases (gone, empty, forks with no commits of their own, no
   Goose source and no mention of the language) and writes the rest to `raw/review.txt` for a person.
4. Each remaining candidate was read and decided by hand. Included ones became `packages/<id>.toml`.

The first run, on 2026-11-03, considered 3,234 candidates and included 154. Most exclusions were name
collisions: 199 repositories using the `pressly/goose` migration tool and 256 about the `block/goose` agent.

`discovery/raw/` holds the intermediate files. It is not committed: it is large and fully reproducible.
All scripts need the GitHub CLI (`gh`), logged in.

## Looking for new projects

Every Monday the `scout` workflow runs **`scripts/scout.py`**, the same pipeline cut down to what is new:

- repository and topic search for repositories pushed since the last run, code search for Goose source,
  forks of `aardappel/goose` made or pushed since, and the upstream issues, pull requests and discussions
  updated since, then one round of the links in the READMEs of the Goose projects it finds;
- `verify.py`'s file checks and `triage.py`'s mechanical exclusions on whatever is in neither `packages/`,
  `candidates.csv` nor `scouted.json`, plus one more: a big project with only a Goose file or two (three at
  most among 300 or more files, such as a syntax sample in GitHub Linguist) is incidental, not a Goose project.

What is left goes to a model, through **`scripts/judge.py`**. It reads each candidate's facts, README and
up to three Goose files, and answers with a verdict and, for a Goose project, the whole entry. The
instructions are in `scripts/judge_prompt.md`: what Goose is (newer than any model's training data), the
namesakes, what belongs, and how entries are written, with real entries as examples. The script then
checks the entry against the schema and against the repository's own wording (six words in a row from the
GitHub description or the README fail it) and sends problems back once.

- `anthropic/claude-haiku-5.5` judges every candidate. When it is unsure, has low confidence or cannot
  produce a valid entry, `deepseek/deepseek-v4.1-flash-1017` judges it again. Both were picked on
  2026-12-01 by judging 86 repositories whose answer was known; a run costs a few cents.
- The entries it is sure of go into one pull request labelled `scout`, after `validate.py` and a site build
  pass, and the scout merges it itself, then starts the build test and the site build on main. A failed
  build does not hold an entry back: the index lists it, marked as failing. Set the repository variable
  `SCOUT_REVIEW` to `true` to leave the pull request open for a person instead. To fix a description or
  drop an entry after the merge, edit or delete its file on main.
- The rest go into an issue labelled `scout`: the doubtful ones with the model's reasoning and a draft
  entry, and the ones it excluded, folded away, in case it got one wrong.

Set repository variables to change it: `JUDGE_MODEL`, `JUDGE_ESCALATE_MODEL` (any OpenRouter model id)
and `JUDGE_BUDGET_USD` (default 1, per run). Without the `OPENROUTER_API_KEY` secret the model step is
skipped and the issue lists every candidate with a draft for a person, as before. Judge repositories by
hand with `python scripts/judge.py --repos owner/name,owner/other`.

`scouted.json` records every repository the scout looked at: `review` (left for a person), `proposed` (in a
pull request) or `excluded` with the reason. Nothing is reported twice. An exclusion that can stop being
true (an empty repository, no Goose source yet, a fork with no commits of its own, a project the model
found too small so far) is looked at again when a search finds the repository again, at most every four
weeks. Delete a repository's record to have it looked at on the next run.

A run reads at most 250 repositories, because the workflow's token gets 1,000 API calls an hour. Finds
from topics, code search, the upstream tracker and README links are read before those from name search,
which are mostly namesakes. The rest wait in `scouted.json` under `pending`, and the run then starts a
queue-only run (`scout.py --queue-only`), which searches nothing, since code search alone takes hours,
and reads the next 250. Runs keep starting each other until the queue is empty, about one an hour
because of the API limit. A run that fails, or reads nothing, stops the chain.

Run it by hand with `--dry-run` to see the report without recording anything, `--since YYYY-MM-DD` to look
further back, and `--sources` to pick searches. `--json` writes the candidates with what was read about
them, which is what `judge.py` takes.

For a full sweep instead, run steps 1–3 again. `raw/review.txt` then lists every candidate with Goose
evidence. Anything in it that is in neither `packages/` nor `candidates.csv` is new.
