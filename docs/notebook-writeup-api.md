# Write-ups from a research record

The notebook turns the research record of a folder into a short paper. The actions are `writeup/*`
on the notebook gateway (`synth_code.notebook_studio.respond`).

| Action | Fields | Reply |
| --- | --- | --- |
| `status` | | `no_record`, or `ready` with the questions and the write-up pages |
| `preview` | `question_id` | the draft, its digest, its tables, Advisor's review, and every claim left out with one reason |
| `create` | `digest`, `question_id` | a new page, with each cited file pinned to its sentence |
| `open` | `page_id` | the page, its evidence, the question its draft answers, Advisor's review of that draft, and what the record would change today |
| `update` | `page_id`, `digest`, `accept`, `keep` | the page after the chosen changes |
| `latex` | `page_id`, `authors`, `rights` | the path and text of `paper/<title>/main.tex` |
| `check` | `page_id`, `names`, `rights` | findings, each with its sentence |
| `export` | `page_id`, `destination`, `authors`, `rights`, `names`, `accepted` | one file with the page and its evidence |

## What enters a draft

A claim enters when each file it cites is in the folder, has the digest the record names, is not
private, and holds every number the claim prints. A number matches a stated value, a count or a mean
of a table, or a win count of two arms, at its printed precision. A seed or a row number matches
only a sentence that names it ("seed 2").

A whole number is found by chance in many files. It counts as checked only when the name of its place
stands beside it: `retries` for "3 retries", `seed` for "8 seeds". Otherwise the draft, the check and
the paper say "found, meaning not checked" (`number_meaning_not_checked`). This finding can be
accepted for an export.

A measured comparison prints the standard error when the cited file holds the rows behind both means.
The smallest number of digits that shows each error sets the decimals of the whole row. A difference
below twice its standard error is not called better or worse. Without rows there is no error, and the
caption of the table says so.

A claim is left out as `withdrawn`, `superseded`, `contradicted`, `private_source`, `untested`,
`no_evidence`, `evidence_not_pinned`, `evidence_not_local`, `evidence_missing`, `evidence_changed`,
`document_changed`, `number_not_in_evidence`, `proof_open`, `claim_changed` or `other_subject`.
`number_not_in_evidence` means that every cited file was read whole. A file whose numbers could not be
read has its own reason, and `detail` names it: `evidence_unreadable`, `evidence_not_text`,
`evidence_malformed`, `evidence_format_unknown`, `evidence_too_large` or `evidence_partly_read`. The
check says `evidence_not_read`. An entry names the
entries it disproves in the field `contradicts` of `research_record_append`; each must exist in the
same project. The record keeps the field as the tag `contradicts:<entry id>`, and a tag written by
hand has the same effect. A summary that reports a gain is contradicted when every measured
comparison with the control shows none.

Evidence that a person marked Contrary or Failed on a notebook block is in the draft too, under "What
does not hold", when no record entry of the question says the same. It is left out only by name: its
file changed, its claim changed since, or its claim shares no run and no file with the question
(`other_subject`). A page that lacks such a sentence says so in `check` (`contrary_not_on_page`), and
one that a person took off the page is listed as `not_on_page`. Other questions, and how many claims
and failed attempts name no subject of this question, are sentences of the draft. The paper ends with
a "Left out" list: every claim and all contrary evidence that is not in its text, each with its reason.

No model takes part in the draft. For a Lean file, the proof state is read from the source. "No open
step" does not mean compiled.

## Advisor's review

Advisor of an attached run can read a draft before the researcher uses it. It gets the sentences, their
claims, the values of the cited files and the failed attempts on record; a private claim is only
counted. It answers with at most eight findings: `unsupported`, `stronger_than_evidence`,
`missing_limit` or `missing_failed_attempt`, each bound to one sentence. A finding that names no
sentence of the draft is refused by itself. A finding never changes the text.

The draft never waits for this. `review` says `reviewed`, or `not_reviewed` with one reason:
`not_asked`, `advisor_off`, `advisor_unavailable`, `advisor_late`, `advisor_failed` or
`advisor_reply_invalid`. A review belongs to one exact draft and is kept in the owner's folder. The
app asks with the companion action `notebook-writeup-review` (`owner`, `notes_root`, `question_id`),
which returns at once; asking again about the same draft reads the same review.

## Coding agents

A connected run has two tools. `notebook_writeup_draft` returns the draft without any private claim,
and `notebook_writeup_check` the findings of a page. Both only read. They answer a run whose
workspace is the folder of the record (`notebook_writeup_other_folder`), and the check needs the whole
page to be shared (`notebook_writeup_page_not_shared`). A new wording goes through
`notebook_propose_edit`. Making, accepting and exporting stay with a person.

## Rewording

A model or a coding agent proposes a new wording through review. The proposal is refused with
`review_rewrite_refused` (`notebook_mcp_rewrite_refused` for an agent) when it changes a number, a unit, a comparison, a negation, the strength, a
cause, the scope or a name. A person accepts every wording.

## Updating

A sentence keeps its identity when its entry is corrected. `open` marks it as changed and gives the
difference. `accept` takes the new text and is refused for a sentence a person edited. `keep` leaves
the words and moves them to the new evidence.
