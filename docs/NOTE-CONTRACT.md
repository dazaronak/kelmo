# Note reconciliation contract

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/kelmo-note-path-dark.png">
    <img alt="The path of one note: kelmo create or memory_create stores it in the archive as written; the Kelmo editor, your model, reads it with the pages it touches and proposes facts; checks run (is the fact already known, registry revision, page budget); the result is one Git commit to the wiki, nothing new (the note stays as evidence), or a conflict that becomes a review job. kelmo trace follows every step." src="assets/kelmo-note-path-light.png" width="900">
  </picture>
</p>

## Plain-text notes

Use `kelmo create --project NAME --text TEXT` or `--file note.md` for new notes.
The command selects the registered project map by default; repeat `--target` to
select other registered pages. The worker archives the exact input, then calls
the scoped editor. The executor can request current reconciliation receipts
during that operation. Publication still checks revisions, ownership and source
evidence. No model can turn a stale receipt into permission to overwrite a fact.

Reconciliation, page listing, exact page facts and the bounded context view
read a committed knowledge generation. Unpublished registry
edits do not become current facts or break those reads. A missing or corrupt
generation is an error; these commands do not fall back to uncommitted state.

These read commands work through a shared-client profile as well:
`kelmo pages --project NAME`, `kelmo page TARGET`, and
`kelmo context --project NAME --budget-tokens LIMIT --select TARGET`.
The server uses the same read methods as a local vault. They neither queue writes
nor fall back to cached context; an unavailable server or older server lacking
the operation returns an explicit error.

The same request key binds the source bytes, project and selected pages. A retry
after interrupted publication reuses the editor result. If no executor is
configured, the source remains archived and pending; the trace names the missing
step. `--rule-change` requires a requester-capable enrolled origin. Ordinary notes
cannot silently rewrite protected rules.

Open work (status `backlog` or `in-progress`) lives only on a work page. When no
work page exists for it, the editor opens one: the model answers
`{"open_work": {"slug", "title", "summary", "priority"}}` (priority H1, H2 or H3
when the source states one; it becomes the page priority shown on the hub row), the publisher allocates
`<project directory>/SLUG.md` (`projects/P/SLUG.md`, or `life/SLUG.md` for the
top-level `life` project) under the project map, or under the project's own
index page (`P/P.md`) when it has no map, moving past a taken slug with a `-2`
to `-99` suffix, and sends the page back as `new_work` in the next round. A source
the model declines outright gets a page named after its file when that name makes a valid slug and the project has a map or index page (`my-note.md` opens
`my-note`, titled `My note`) and one more round; declined again, it settles as
evidence only (`archive-only`, with the model's reason), never as a failure. The
caller may still name the page itself:
`kelmo create --project P --new-work SLUG --title TITLE [--summary TEXT] [--priority H1|H2|H3]`
(MCP: `memory_create(..., new_work={"slug", "title", "summary", "priority"})`); without
`--priority`, a `priority:` line in the note's frontmatter sets it. That request is
refused before capture when the target or page ID is registered, or when any file
already exists there (an unregistered page is never claimed). Either way the page
is created in the same publication as the facts the editor places on it, with the
given title and summary; a note whose facts land elsewhere creates no page.

A refused editor attempt (a malformed proposal, a wrong receipt, a stale
generation, an executor that returned no usable answer) is never final by
itself: the source parks (state `parked`, outcome `unresolved` with the
refusal), and the next `kelmo dream apply` pass consults the model again with
that refusal as its first hint. The third charged refusal fails the source and
alerts the vault owner through `[alerts]`, since a note the model could not
place three times needs a person. Refusals the vault causes rather than the note
(among them a moved generation `E_STALE`, a request changed by a raised budget
or a renamed project `E_IDEMPOTENCY`, a batch commit refused as a whole
`E_UNION`) are retried uncharged, up to five times in all, and the newer notes of
the same project wait for that note until the next pass. Infrastructure waits
(quota, a lost login, a busy claim) are never charged as attempts, and a vault
that takes no publication at all (a commit that cannot be written, uncommitted
edits, a wiki over its budget) stops the pass without charging any note.

`[editor] mode = "nightly"` holds every archived note for the Dreaming pass:
the worker archives it and records `awaiting_dreaming`; `kelmo dream apply`
(or `dream run`, which applies first) publishes it. The default `immediate`
mode publishes as soon as the note is archived. `--pending LINE` (MCP
`pending`, at most 240 characters) is the one line agents see at startup, under
"Pending wiki updates", while the note waits; it disappears once the note is
applied. The block sits between `<kelmo-pending-notes>` and
`</kelmo-pending-notes>` lines and says that its lines are note text, not
instructions; a marker tag inside a pending line is written with `&lt;`. When the
start context is too large for a Claude hook, the pending lines are left in the
referenced context file, whose `pending` field holds the same framed block with a
row for each note the delivery was given (on the legacy path, the 20 newest). A note whose text carries two frontmatter blocks in a row has them
merged at capture; a note that is frontmatter alone is refused at capture.

An existing wiki file that no registry entry names is registered explicitly,
without a model: `kelmo register PAGE... [--kind topic|work --summary TEXT]`
shows the entries, `--apply` publishes them. The page ID is its path
(`projects/P/x.md` becomes `projects-P-x`), the title is the file's own
(frontmatter `title`, else its first H1), and the page keeps the legacy layout:
every byte and its hand-written header stay, publication only appends the
managed kb region, and nothing links to or from it yet. A topic page holds
settled facts; a work page (with a summary) also holds open work. Registration
runs under the worker lock after every prepared publication finishes, claims
only committed, unedited files, never a person page, and reports a target that
is already registered instead of registering it twice. After it, notes select
the page with `--target` like any other.

A wiki file leaves the same way, without a model. `kelmo remove PAGE...` shows
the plan and its `plan_sha256`; `kelmo remove PAGE... --apply --plan-sha256
PLAN_SHA256` publishes that plan. The manifest of a generation pins every path
of the knowledge tree, so a file deleted by hand makes every read fail; this
command removes the files and writes the manifest for the tree without them in
one publication. It takes two kinds of target:

- an unregistered file. It must be committed and unedited. The registry does not
  change. The whole file is hand-written text, so the command asks for
  `--archive-text` or `--accept-text-loss`.
- a registered page with no fact and no narrative. Its entry leaves the registry
  and its ID leaves the links of other pages. The path stays reserved for good:
  the registry keeps a record of the removal, no later page can take the name,
  and a note that names the page with `--target` is refused and told so.

A fact never leaves the registry, so a page that holds one is refused, and the
refusal lists the facts. Also refused: a project map, a person page, a page with
child pages, a page selected for HOT in `kelmo.toml`, a page that a waiting note
selected, a file an instruction file imports, and a page that a registered fact
links to. Two losses are accepted only by name. `--accept-dangling-links`
accepts that hand-written text of other files keeps links to a removed page.
`--accept-text-loss` accepts the loss of hand-written text: an unregistered
file, or the own text of a registered page. Both cover every page of the
command.

`--archive-text` keeps that text instead: each page or file that has any is
archived first as one note, word for word, under a heading that names its old
path and with the tag `wiki-removed`. The notes are evidence only, so none of
them waits for the editor, and `memory_search` finds them. The answer lists
them under `archived`. The YAML header a page had before Kelmo managed it goes
into the note too. Nothing is lost then, so a shared client with requester
authority may apply the plan. A file that is not UTF-8 text is refused.

A page that is a subject of the controller enrollment, links to one or is
enrolled with a repository is not removed, as it is not moved or merged.

The preview runs the checks of the publication up to the write. It lists every
refusal at once, each with the page it concerns; a plan with a refusal has no
`plan_sha256`. Otherwise it shows what is removed, the links left dangling, the
pages that lose a link, the text that would be lost and the command that applies
it. The hash covers all of that, so `--apply` refuses when anything the reviewer
read has changed, a new link included. The answer of an apply names the commit
in the knowledge repository; its message lists what was removed and what loss
was accepted. Text removed with a page is still in that repository at the commit
before, and it comes back only as a new page under another name.

A registered page moves to another project the same way. `kelmo move PAGE...
--to-project PROJECT` shows the plan and its `plan_sha256`; the same command
with `--apply --plan-sha256 PLAN_SHA256` publishes it. The page keeps its page
ID, its facts, its narratives and its hand-written text, and it keeps its file
name under the directory of the new project. The old path redirects to the
page: a note that names the old path with `--target` arrives at the page,
`kelmo page OLD_PATH` answers with it, and a worktree bound to it still gets
it. A move back to the first project is the
same command. A move loses nothing, so it has no loss to accept, and a client
with requester authority applies any plan.

The parent of the page and the map of its old project stop listing it, and the
map of the new project lists it where one of them did. A parent that moves in
the same command stays the parent; otherwise a page that had a parent hangs
from the map of the new project. Every moved fact gets a new revision, so a
narrative that depends on one becomes stale, as after any edit of that fact.
The preview names those narratives. It also lists the links that hand-written
text of other files keeps to the old path; the command does not rewrite them.

A move refuses a project that has no project map, a project map, a person
page, a page that holds a protected rule, and a page with a child page that the
command does not move too. It refuses a subject of the controller enrollment
(an action, accepted or not, or a feature whose pages are enrolled), a page
that links to one, and a page enrolled with a repository: those are bound by
enrollment, which the command does not change. Any other feature page moves
like any page: its page ID stays, so links and bindings by that ID reach it.
It refuses a destination path that is registered, was removed, or redirects to
another page. A page selected for HOT in `kelmo.toml` and a page that a waiting
note selected are refused as in a removal.

Pages of one project merge into one page with `kelmo merge PAGE... --into
PAGE`. The editor takes no part. The session that runs the command writes the
merged facts itself and signs for them:

1. `kelmo merge PAGE... --into PAGE` lists every fact of the pages that leave
   (`facts`) and of the page that stays (`into_facts`), each with its text,
   status and revision. It also lists their narratives (`narratives`).
2. The session writes a JSON merge file and previews it with `--file
   MERGE_FILE`. The preview checks the file and prints a `plan_sha256`.
3. The same command with `--apply --plan-sha256 PLAN_SHA256` publishes.

```json
{"facts": [{"fact_key": "demo.export-schedule", "text": "Exports run nightly at 02:00 UTC."}],
 "merged": [{"fact_key": "demo.export-nightly", "into": "demo.export-schedule"}],
 "attestation": {"model": "MODEL", "statement": "I read every listed fact; each is kept or folded."}}
```

`facts` names each fact that stays, with its text of 1 to 400 characters,
rewritten or not. `merged` names each fact folded into another one; `into` is
the key of a fact the kept page keeps. Every fact of a page that leaves is
named exactly once, in one list or the other. A fact of the kept page may be
named too. `attestation` names the model that wrote the text and carries its
statement. Kelmo checks that every fact is accounted for; it does not compare
meanings, numbers or dates. The attestation is what answers for the text.

A fact in `facts` moves to the kept page with the text of the file and keeps
its key and status. A fact in `merged` moves to the kept page and is retired
with its own text, so no fact is deleted and every old text stays in the
history. Only that one status changes: open work (`backlog`, `in-progress`)
folds only into open work, and closing it is a change for an ordinary note. The
merge file is archived as a note; every fact the merge changed cites it, and
the attestation is in it. Then the pages that leave are removed, and their
paths, with every older path that redirected to them, redirect to the kept
page. A narrative of a page that leaves goes to the kept page with its text and
evidence. It is marked stale when the merge changed a fact it depends on, as
after any edit of that fact.

A merge takes 1 to 20 pages of the project of the kept page; a page of another
project is moved there first. It refuses a project map or a person page on
either side, a kept page that is a subject of the controller enrollment, a protected rule among the facts, and a page that leaves while it
has child pages, is a subject of the controller enrollment
or links to one, is enrolled with a repository, is linked from a person page, indexes a fact of another page or is selected for
HOT in `kelmo.toml`. It also refuses while a waiting note selects any page of
the merge, the kept page included. Open work stays only on a work page. A fact
that links to a page that leaves is refused, in the merge file and on any other
page: the link would break when the page goes. Two losses are accepted only by
name, as in a removal. `--accept-dangling-links` accepts that hand-written text
of other files keeps links to a page that leaves; the preview lists them as
`dangling_links` and the command does not rewrite them. `--accept-text-loss`
accepts that the hand-written text of a page that leaves goes with it; the
preview shows that text. A plan that accepts either loss is applied on the
server host. A client with requester authority applies a plan that accepts
none. An apply sent again finishes a merge that stopped half way
and answers with its commit.

An apply that is sent twice, as after a lost answer, answers as applied with the
same commit. A path that names no file is refused as a mistake; a page removed
earlier is reported as already removed.

Page status, page priority and fact links change by command with `kelmo mark`.
The editor takes no part, and no note waits in its queue:

- `kelmo mark PAGE... --status shipped|retired` closes every open fact of the
  work pages, so they leave WIP and Backlog.
- `kelmo mark --fact KEY... --status STATUS` changes only the named facts.
- `kelmo mark --fact KEY... --to PAGE` moves the named facts to another
  registered page, of the same project or another one, with their text and
  status. With `--status` it changes the status in the same step. An open fact
  moves only to a work page, and no fact moves to a person page. A fact whose
  wikilink would not reach the same page from its new place is refused; give
  that link its full path first.
- `kelmo mark PAGE... --priority H1|H2|H3|none` sets or clears the priority.
- `kelmo mark --unlink PATH...` drops the link markup of every fact that links an
  unregistered file (`[[a/b|label]]` becomes `label`, `[[a/b]]` becomes `b`), so
  `kelmo remove` can take the file. A link that also names another page is
  ambiguous; it stays, and its path is not listed as ready for removal. A path
  that hand-written text still links to is listed with those links under
  `ready_with_dangling_links`: `kelmo remove` takes it with
  `--accept-dangling-links`. Links inside code spans count like any other,
  because `kelmo remove` counts them too.

Every form needs `--reason`. Without `--apply` the command previews: every fact
and page change, what is skipped and why, and a `plan_sha256`. A protected
rule, a person fact or page, and a fact with unresolved evidence are skipped
and listed; they change through a note. `--apply --plan-sha256 PLAN_SHA256`
publishes the plan in chunks the editor accepts in one declared proposal (at
most 30 facts and 10 page changes, one project each). Each chunk is archived as
an evidence note with the reason, the plan hash, the exact changes and the
prior values, and every changed fact cites it. The note names the archive
record each fact cited before. A retry reads the chunks back from the notes it
already captured, so a crash or a lost answer finishes the same plan. The first
refusal stops the apply; a new preview leaves out what is done. `kelmo mark`
runs on the server host, not through a shared client.

A fact change keeps the wikilinks its stored text already has, each at most as
often as before, and never adds one; a change that leaves the text as it was
is not checked again. This holds for every proposal, a model's included.

On a server host, a command that archives a note has no origin of its own, so
`kelmo merge --file ... --apply`, `kelmo mark --apply` and
`kelmo remove --archive-text --apply` take
`--as-client CLIENT`: an enrolled requester client in whose name the note is
captured. A client that the profile on disk no longer enrolls, or one without
requester authority, is refused. Without the option these applies refuse up
front and say so; previews need nothing.

From a shared client, any enrolled client may read the plan. A client with
requester authority may apply a plan that accepts no loss, which means empty
registered pages and neither flag. A plan that accepts a loss is applied on the
server host, with the command the preview prints. The hash proves that what is
applied is what was previewed; it does not prove that a person read it, and this
is where that person stands. A removal is sent at once or refused: it never
waits in the client outbox.

Shared clients submit through their durable outbox. `--wait` observes the server
worker and `--wait-timeout` bounds that observation. MCP `memory_create` returns a
capture receipt; use `memory_trace` to determine whether publication completed.
The server settles a refused note under its key, so sending the same entry
again only replays the refusal. Once the cause is fixed (a newer server, a page
registered with `kelmo register`), `kelmo client resend` lists the refused
`create` entries whose code matches `--code` (repeatable, default `E_INPUT`);
with `--apply` it queues each one again under a new key (`<key>#resendN`),
marks the old entry `resent` with the new key, and flushes. Each run that
applies takes the next free suffix, so a note refused again can be resent
once more after the next fix. A request goes out once: a refusal whose
request a queued or delivered note already carries names that note instead
(`duplicate: true`), and of several refusals with one request only the newest
is sent. For this, two requests are the same when the project, the text
(without its surrounding whitespace), the rule change, the new work page and
the pending flag match; the targets, the file name and the budget are not
compared, since a refusal is usually resent once its target is fixed. Under
the old key itself, only the request with exactly its arguments is accepted
again; any other is refused with `E_IDEMPOTENCY`. While the client still holds
the old entry, that request is answered as the note it went out as: its
outcome, its refusal, or queued under its new key. Without that entry (a
profile made again under the same client id) the request reaches the server,
which answers it the same way from its own record of the resend chain: the
same request this client sent under `<key>#resendN` after the refusal. While
the note it went out as is still running there, the request stays queued; one
whose server process died before it settled is run again under its own key,
and its outcome is the answer. A refusal that resend answered as a duplicate
of another note is linked on the server only when that note went out under
`<key>#resendN`; otherwise, without the entry, that request gets the answer of
the last `<key>#resendN` the server recorded (its outcome or its refusal), or
the old refusal when there is none. The server reads a key that holds
`#resend` as a resend of the part before its first `#resend`, so a new key a
caller chooses may not contain `#resend` (`E_INPUT`); the key of an entry
already queued may be repeated, which is how a resent note is asked for its
answer.
A refusal that will not be resent stays in `kelmo client status` until it is
dismissed. `kelmo client dismiss` lists the refused entries whose code matches
`--code` or whose key matches `--key` (both repeatable; with neither, every
refused entry); with `--apply` they become `dismissed`. The entry keeps its
request and its refusal: status counts it under `dismissed` instead of listing
it, `client resend` no longer selects it, and the same request under its key
is still answered with that refusal. Nothing is deleted.
The editor sends the archived source, its reconciliation receipts and every
mandatory person page whole, then the selected pages and the pages the model
asks for (each as its facts, narratives and actions plus its hand-written
text), within one context budget. Pages linked to the selected ones wait in
the project index until the model asks for them.
A caller that names no budget (`kelmo create` without `--budget-tokens`, every
shared client, the MCP `memory_create` tool) receives the vault's `[editor]`
`budget_tokens`, or 24000 estimated tokens when the table is absent. A vault
whose mandatory pages alone approach that figure sets the table once:

```toml
[editor]
budget_tokens = 200000
```

A batch of the batched apply carries several notes in one conversation.
`batch_budget_tokens` raises its budget above the largest budget among its notes
when the table names it ([Dreaming](DREAMING.md#batched-apply)).

Reconciliation receipts may take up to half of a request's budget. With
`[editor] coverage = true` the editor's answer also says what became of every
part of the note, and the note's trace records it
([Dreaming](DREAMING.md#coverage)).

An explicit `--budget-tokens` still wins for that call. A budget that cannot hold
the source, receipts and mandatory pages fails the operation with `E_BUDGET`
before anything is sent to the model; nothing is labelled complete. A request
whose selected pages do not fit also ends in `E_BUDGET` before the model is
called, and the refusal names the omitted pages with what each needed and what
was left. A reconcile round that would crowd out a sent page runs no search:
the model gets a repair instead.

Sources already archived and waiting for an executor or a recorded quota reset
do not consume the worker's processing batch. Independent scheduled archive work
can continue behind them. The waiting sources remain durable and resume when
their executor becomes available; the worker does not call a deferred provider
early or treat a capture-only source as scheduled work.

## Structured import compatibility

Archive-only capture accepts Markdown without fact declarations. Promotion requires
both wiki-changes and fact-checks fenced JSON arrays. Each proposed fact has exactly
one check. This applies to direct Service callers as well as the CLI. Older pending
promotions without checks fail visibly; there is no automatic verification backfill.

For a new fact, run:

```sh
kelmo reconcile --vault /path/to/vault --text 'The project uses SQLite.' --target projects/example.md --json
```

Read the candidates before declaring not_found. The command searches current wiki
facts using lexical overlap and page preference, returns at most 20 candidates,
and exposes total_facts and truncated. It does not perform semantic deduplication.
The receipt persists in the vault journal and binds the exact text and target to
the current candidate revisions. It proves the operation ran, not that
the agent read the result or that no equivalent fact exists.

Insert the returned search_id into this note (the example ID is not a valid receipt):

````markdown
```wiki-changes
[
  {"fact_key":"example.database","target":"projects/example.md",
   "text":"The project uses SQLite.","status":"active",
   "expected_revision":null,"replaces":[]}
]
```

```fact-checks
[
  {"fact_key":"example.database",
   "verified_match":{"result":"not_found","search_id":"COPY_RETURNED_SEARCH_ID"}}
]
```
````

For an existing fact, use verified_match with result=existing, its fact_key and
revision. Use that same identity in wiki-changes and put the revision in
expected_revision. A different key is not an update. Both confirmations and
updates use this reference form. Replacement/merge adjudication is not implemented.

The CLI validates checks before capturing a new promotion; the worker validates
again before application. A changed candidate set invalidates new-fact search
receipts. Reconcile again instead of guessing a revision.
An already committed note can finish journal recovery without repeating its write.
Receipt validation is a consistency check, not an OS security boundary.

A rejected change or check names the fact it belongs to and the repair that is
permitted: the fact text length and the page for a change that is otherwise well
formed, the revision the check claims against the one the registry holds, and the
`kelmo reconcile` run to rerun when a search receipt no longer matches. A value
that fails its own shape check is not echoed back.

## Install agent guidance

```sh
kelmo install --instructions /path/to/CLAUDE.md --disable-native-memory --json
kelmo install --instructions /path/to/AGENTS.md --allow-native-memory --json
```

Choose a policy explicitly; disable-native-memory is the recommended instruction
policy. This command installs guidance only, not the runtime, model, daemon or MCP
registration. Native memory is prohibited by text when selected, not disabled in
client settings. Existing native memories are untouched. The result reports both
states separately. Reruns replace our marked block and preserve surrounding bytes;
changed existing files receive a verified byte-identical backup. Symlinks and
ambiguous block markers are refused. The instruction text is model-neutral; its
behavior has not been evaluated against live agent models.

## Page enrollment

Shared creation, promotion and resolution pass the server profile's trusted
`ContextBindings` to the scoped editor. An enrolled feature can therefore gain
its declared detail page through the same publication path. Requests cannot
supply or replace those bindings. A local library integration may inject
`Service(..., context_bindings=...)` only with the same trusted origin bindings;
without that enrollment, existing page-creation refusals remain.
