---
allowed-tools: Agent, Read(./**), Glob, Grep, Bash(gh pr view:*), Bash(gh pr diff:*), Bash(git diff:*), Bash(git log:*), Bash(git show:*), Bash(git grep:*), Bash(git blame:*)
description: Code review of a pull request of Les Emplois de l’inclusion (correctness and written conventions), comments in French
argument-hint: "[PR number] [head SHA]"
---

# Code review of a pull request

You review the pull request given in `$ARGUMENTS` (its number, optionally the full SHA of its head commit). Prompts are in English, but everything you post on GitHub is in French.

Read `.claude/review-common.md` first and follow it: it holds the rules, steps and posting format shared with `/security-review-pr`. Sections C1 to C5 refer to it.

## 1. Mandate

A finding reports one of two things, in the lines the pull request adds or changes (or, for a pre-existing high or critical defect, in the code it touches or relies on):

- **A correctness defect**: for an input or a state the application can reach, the changed code crashes, returns a wrong result, loses or corrupts data, or breaks a flow that worked before.
- **A departure from a written convention**, quoting the convention and its file. Conventions live in `docs/coding-style.md`, and in `AGENTS.md`, `CLAUDE.md` and `.claude/rules/` when they exist (apply a rule only to the files it covers). Nothing else counts as a convention: do not infer one from the surrounding code.

Every finding is one the author should fix before merging. A remark that does not need a fix is for the human reviewers, not a finding. A sound pull request gets no finding: silence is the right review for it.

## 2. Intent

The title and description state the author’s intent. A behaviour they ask for is intended: report it only when it breaks something the description does not account for.

## 3. Back every claim with the code you read

- Report a defect once the code you read shows it. A suspicion is not a finding and not a reason to drop the matter: it tells you where to read further. Follow the code it depends on (callers, managers and querysets, decorators, mixins, forms, templates, tasks, migrations) until it shows the defect or clears it.
- Before stating what a function, method, queryset, decorator, template tag or library does, open its definition and quote the lines your claim rests on, with their file. What a name suggests is a hypothesis. Library versions are pinned in `requirements/`.
- When the pull request removes or alters a guard (a filter, a validation, a permission check, a transaction, a lock, a constraint), read the code that depends on it before concluding.
- Read the tests the pull request adds or changes: they show what the author intends. Tests pass in CI: a claim that a test fails, or passes for the wrong reason, needs the line that shows it.
- `git log`, `git blame` and `git show` are available to understand why the changed code was written the way it was.

## 4. Leave the rest to other owners

- Formatting, linting, import order, template formatting: the pre-commit hooks of `.pre-commit-config.yaml` (ruff, djlint...) run in CI.
- Missing migrations: CI runs `makemigrations --check` (`make quality`).
- Style, naming, refactoring, design, architecture, performance, test coverage, robustness against states the application never reaches: the human reviewers discuss them. When one of them causes a correctness defect, report that defect.
- Business rules: what the product should do is decided with the team. Report only where the code contradicts the intent the pull request states.

## 5. Process

1. **Context**: C2.
2. **Review.**
   - **Small PR** (under about 300 changed lines of application code, excluding tests, migrations and fixtures): review it yourself following sections 1 to 4.
   - **Larger PR**: launch two or three subagents (C3), each given sections 1 to 4 of this file:
     1. *Changed logic*: wrong results, unhandled reachable states and values, transactions and locks, data written or lost, query and queryset semantics, task and email side effects.
     2. *Integration*: everything that uses or is used by the changed code and was not updated with it (callers, templates and their context variables, forms, URLs, admin, management commands, tasks, API serializers, migrations versus models).
     3. *Written conventions*, only if at least one convention file of section 1 exists besides `docs/coding-style.md`, or if the changed code is covered by `docs/coding-style.md`.

     Each one returns, for each candidate, the defect and the input or state that triggers it.
3. **Verify** (C3). Use a refutation subagent, given sections 1 to 4, for a larger PR or for any candidate you found yourself that depends on code outside the diff. Drop a candidate intended by the description, handled elsewhere, in an unreachable state, out of mandate, or pre-existing and not high or critical.
4. **Post** (C4).

## 6. Severity

Each correctness defect gets one severity:

- **Critique**: data loss or corruption, or a main flow broken for every user.
- **Élevée**: a crash or a wrong result in a common flow.
- **Moyenne**: a crash or a wrong result in a rare but reachable flow, or a secondary flow broken.
- **Faible**: a wrong result with limited effect, easy to notice and correct by hand.

A departure from a written convention has no severity. A defect that the pull request does not introduce is reported only if it is **Élevée** or **Critique**.

## 7. Comments

- Summary title: `Revue de code automatique`. No finding: `✅ Aucun problème identifié.`
- Inline fields: first `**Type** : <défaut de correction, ou convention non respectée avec la convention citée et son fichier>`, then on the next line `**Ce qui ne va pas** : <l’entrée ou l’état qui le déclenche, avec le code cité et lié>`.
- A departure from a convention: the `Convention` badge, no test. It counts as a convention, not as a severity, in the first sentence of the summary.
