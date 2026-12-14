# Packaged operator resources and ownership

`skills.py` discovers `dryheave-create-voice`, `dryheave-create-case`,
`dryheave-run-baseline`, `dryheave-create-bench`, `dryheave-run-bench` and
`dryheave-explain-results` (`SKILL_NAMES`, one per skill in `commands.py`'s `Skill`)
through `importlib.resources` in the installed `dryheave` package. The wheel and
sdist ship their agent-neutral SKILL.md bytes and the standalone public examples.
No checkout path, global installation or dynamic network fetch is needed.
`advanced example write --target FRESH_DIRECTORY` copies the offline Python demo and real
bench guide from those installed resources. It refuses existing destinations.

`advanced skills list` lists the bundle. `advanced skills list --target PATH` and
`advanced skills doctor --target PATH` inspect the explicit target read-only, reporting
`missing`, `current`, `outdated` or `conflict`. `install` defaults to the initialized
workspace's configured skills path (`.agents/skills`); explicit `--target` works
outside workspaces too. `dryheave init` and `dryheave update` call `refresh_skills` for that path and for
`.claude/skills` in the workspace: it reads each skill's status, retires the old
skill folders under the target flock, then installs the missing and outdated ones in one
locked `manage_skills` call, and returns a `SkillRefresh` with what it changed, which retired skills it
removed, which skills it refused as conflicts, or the error that stopped the whole
folder. A refused skill or folder is reported
instead of failing the command. `advanced skills doctor`, `advanced skills update` and
`advanced skills uninstall` require `--target`.
Optional positional skill names select a distinct subset, otherwise all six
are selected. Targets are never inferred from the operator's agent or HOME.
Listing/doctor do not create an absent target or store.

Each installed directory contains SKILL.md and `.dryheave-owned.json`, a strict
schema-version-1 manifest with owner, skill name, package version and SHA-256 of
the exact installed file. Version/hash differences from the current bundle mark
an intact older installation as outdated. The stored hashes establish ownership
of bytes for maintenance, not cryptographic authenticity or access control.

Every selected directory is checked before any skill content changes. Install
skips exact current owned installations without rewriting files. It refuses
foreign or edited collisions, even byte-identical content without ownership,
and requires explicit update for intact outdated owned installations.
Update installs missing selected bundled names into an existing target.
Existing selected skills and uninstall targets require matching ownership names, exact expected entries,
regular files and bytes matching the old owned hashes. Foreign extra files,
missing files, changed bytes and malformed manifests cause refusal; the operator
must preserve/review the conflict or select another target. There is no force or
adopt mode. Unselected sibling directories remain untouched.

`RETIRED_SKILL_NAMES` lists the six names earlier versions installed; the name lists live
in `skill_names.py`, below every service. The ownership manifest accepts them so a retired
folder can be verified. `refresh_skills` (so `init` and `update`) removes a retired folder only when it
holds a dryheave ownership manifest and its files still match the recorded hashes, under
the target flock (taken before the locked install) and with the same verified unlink as
uninstall. `advanced skills update` with no names runs the same retirement first and lists
`retired` and `kept_retired` in its result. An edited, incomplete
or malformed retired folder is kept and reported as a conflict; a folder with a retired
name but no manifest, or an entry that is not a directory, is not dryheave's and is left
alone without a report. The workspace commit includes a removed folder only when `HEAD`
tracks files under it (`tracked_paths`), since `git add` refuses a path that matches
nothing.

Filesystem helpers reject symlinks in directory components and file reads. Targets
cannot be filesystem roots or contain parent traversal. A target directory flock
serializes cooperating lifecycle writers without creating a lock file alongside
foreign skills. File publication is atomic. Uninstall removes only the verified
SKILL.md and ownership file, then the empty owned directory; it never recursively
deletes a target. An interrupted I/O operation can leave a partial installation
or a manifest/content mismatch; a later operation reports the conflict and
preserves those bytes for review. Multi-skill operations are prevalidated, not a
transactional filesystem rollback. Concurrent external edits are outside this
cooperative ownership model.

These operator skills help select evidence and explain actual public JSON fields.
They are not runtime roles or trusted graders. `NativeRecipe.disabled_skill_names`
defaults to `ALL_SKILL_NAMES` (the six names and the six retired ones), so bench,
baseline and captured profiles run the agent under test with all of them disabled; an explicit list in a capture spec is preserved.
Skill installation changes neither that default nor agent global configuration. Use the target directory actually recognized by
your operator agent and reload its discovery according to that agent's behavior.

Runtime `doctor` is separate from ownership review: it reads package/runtime
information, finds executable paths and probes only tui-test's version against the
supported 0.1.x range. It does not download tools (`init` installs tui-test only
after the user agrees), launch agents/models, inspect credentials, discover
configuration or imply a successful authenticated native trial. Diagnostic success
is represented by `data.ready`; the command can successfully report missing tools.
