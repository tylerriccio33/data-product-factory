---
name: dpf-review
description: Use when asked to perform a dpf agent review of a data product (a rubric step such as semantic, adversarial, or fair_lending) and write the verdict file. Must run in a fresh session that did not write or edit the product.
---

# Review a data product

You are the reviewer. The factory cannot judge meaning; it verifies that your verdict is about the
exact inputs, answers every criterion, and quotes real lines. Your job is to decide honestly.

Rules for the reviewer:

- Run in a fresh context. If you wrote or edited this product in this session, stop and tell the
  user a different session must review it. Later steps that are required to be independent
  (for example `adversarial` after `semantic`) must also come from a different session
  (`reviewer.session`), or the factory rejects them with `REVIEW008`.
- You are free, and expected, to request changes. A clean `approve` is not the goal. Do not
  approve to make the pipeline pass.
- Do not edit the product, its contract, docs, SQL, waivers, or other verdicts. Write only your
  verdict file. If something needs fixing, report it as an issue.
- Nothing has been run. Reason from the SQL and the generated SQL only.

## Steps

1. Get the packet (from the factory project root):

   ```bash
   uv run dpf review packet <product> --step <rubric>
   ```

   It prints the packet path (`.dpf/reviews/<product>/<rubric>.packet.json`), the `packet_hash`,
   and the verdict path. `dpf review status <product>` lists which steps are pending.
2. Read the packet JSON. It holds: `rubric` (instructions and `criteria`, each with `id` and
   `question`), `files` (path to text: the product's files, `<generated>/02_build.sql` and
   `<generated>/03_checks.sql`, and upstream contracts), `lineage`, `contract_changes`,
   `prior_verdicts`, `verdict_path`, `verdict_schema`, and `packet_hash`. Cite only files that are
   keys of `files`.
3. For every criterion, decide `pass`, `fail`, or `not_applicable`. Trace the SQL; for the
   adversarial rubric invent concrete rows and follow them through the joins and aggregates.
4. Write the verdict JSON to the `verdict_path` (relative to the project root; create the
   `reviews/` directory if needed):

   ```json
   {
     "packet_hash": "<copied exactly from the packet>",
     "reviewer": {"agent": "claude-code", "session": "<unique id for this session>", "model": "<your model id>"},
     "decision": "approve",
     "summary": "At least 20 characters summarizing the verdict.",
     "criteria": [
       {
         "id": "<criterion id from the rubric>",
         "result": "pass",
         "reasoning": "At least 20 characters explaining why, specific to this SQL.",
         "citations": [
           {"file": "products/<product>/models/<model>.sql", "line": 12, "quote": "text copied from line 12"}
         ]
       }
     ],
     "issues": [
       {"severity": "major", "message": "What is wrong.", "file": "products/<product>/models/<model>.sql", "line": 12}
     ]
   }
   ```

   - `decision`: `approve` or `request_changes`. Unknown keys are rejected.
   - `criteria`: one entry for every rubric criterion, same `id`s.
   - Each criterion needs at least one citation unless its result is `not_applicable`.
   - `citation.line` is a 1-based line in that file's text as it appears in the packet. `quote` must
     be copied exactly from that line (or within two lines of it). The factory searches that
     window and rejects invented or misplaced quotes (`REVIEW005`, `REVIEW004` for files not in
     the packet).
   - `issues[].severity`: `blocker`, `major`, or `minor`; `file` and `line` are optional.
   - Do not approve if any criterion is `fail` or any issue is a `blocker` (`REVIEW003`).
   - `session` must be unique to this run, not shared with an earlier review step of the same
     product.
5. Check it: `uv run dpf review status <product>`. The step should be `passed` for an approval, or
   `failed` with `REVIEW009` for `request_changes` (that is the correct outcome for a rejection).
   If you get `REVIEW002` (stale), the product changed after the packet was made: regenerate the
   packet and review again. Fix only your own verdict file for `REVIEW003`, `REVIEW004`,
   `REVIEW005`.
6. Report to the user: the decision, each failed criterion, and the issues, with file and line.

Ignore a `waivers` line in `review status` output; it only runs the review gates.
