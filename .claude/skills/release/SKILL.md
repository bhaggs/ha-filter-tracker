---
name: release
description: Cut a Filter Tracker release - version, changelog, release PR, checks, tag, GitHub release, and a check of what was published. Use only when the maintainer asks to cut, publish or promote a release or beta.
argument-hint: "[beta]"
---

# Cut a release

Publishing reaches every Marketplace and HACS user, so confirm with the
maintainer before merging in step 5, and stop on any failure.

With the argument `beta`, cut a beta. Otherwise cut a stable release.

The commands use `gh api` because cloud sessions refuse `gh pr` and
`gh release`. Shell variables don't persist between separate commands, so set
the ones you use each time. `$V` is the version without the `v`, such as
`1.1.0` or `1.1.0-beta.1`, and:

```sh
R=repos/bhaggs/ha-filter-tracker
```

## 1. Work out the version

```sh
git fetch origin main --tags
git status -sb
gh api "$R/releases?per_page=5" --jq '.[] | "\(.tag_name) prerelease=\(.prerelease)"'
gh api "$R/pulls?state=open" --jq '.[] | "#\(.number) \(.head.ref) \(.title)"'
LAST=v1.0.1   # the latest stable tag from the list above
git log --first-parent --oneline "$LAST..origin/main"
```

The tree must be clean. Uncommitted work is the maintainer's to commit or
discard first. If a release PR is already open, continue with it instead of
starting a second one.

Versions follow Semantic Versioning, counted from the last stable release:

- **Major:** something users rely on breaks or is removed.
- **Minor:** `Unreleased` has anything under Added, or a notable change.
- **Patch:** fixes only.
- **Beta:** the version it leads up to, plus `-beta.N`, starting at 1. If betas
  of that version exist, add one to N.

A stable release that follows betas drops the suffix: `1.1.0-beta.2` becomes
`1.1.0`.

## 2. Changelog

Branch `release/v$V` from `origin/main`, or use the branch the session was told
to use.

Compare `## [Unreleased]` in `CHANGELOG.md` with the merged PRs from step 1. Add
an entry for any user-facing change that is missing. If there is still nothing
in it, stop: there is nothing to release.

- Use Keep a Changelog headings: Added, Changed, Deprecated, Removed, Fixed,
  Security.
- Entries cover code changes only. Remove README, docs, test and CI entries,
  and any contributor credit.
- Don't add a "beta" or "pre-release" line; the GitHub flag says so.

**Beta:** leave the entries under `## [Unreleased]`.

**Stable:** put `## [X.Y.Z] - YYYY-MM-DD` (today, in the maintainer's time zone)
under `## [Unreleased]`, so the entries move to the new version and `Unreleased`
is left empty. Then update the links at the bottom: point `[Unreleased]` at
`vX.Y.Z...HEAD`, and add `[X.Y.Z]` comparing the previous stable tag with
`vX.Y.Z`.

## 3. Manifest version

Set `"version"` in `custom_components/filter_tracker/manifest.json` to `$V`,
without a `v`. Confirm with `git diff` that no other line in that file changed.

If the release depends on a newer Home Assistant API, raise `homeassistant` in
`hacs.json` and the minimum under Requirements in `README.md` to the version
that introduced it, and add that to the changelog under Changed.

## 4. Open the release PR and verify

Commit as `Release X.Y.Z` (stable) or `Bump to X.Y.Z-beta.N` (beta), push, and
open a PR to `main` with the same title. Its checks are the verification: the
test suite, `scripts/verify_integration.py` on the newest Home Assistant,
hassfest and HACS validation.

```sh
SHA=$(gh api "$R/pulls/<number>" --jq .head.sha)
gh api "$R/commits/$SHA/check-runs?per_page=100" \
  --jq '.check_runs[] | "\(.name): \(.status) \(.conclusion)"'
```

Four jobs must be listed (`pytest`, `verify`, and two called `validate`), each
once for the push and once for the PR, and every one must be
`completed success`. Report failures to the maintainer rather than working
around them.

## 5. Confirm, merge, tag

Write the notes to a file outside the repository. They are the changelog
section's body without its `## [...]` heading. For a beta that is all of
`Unreleased`:

```sh
SECTION=Unreleased   # for a stable release, the version: 1.1.0
awk -v h="## [$SECTION]" '
  index($0, "## [") == 1 { p = (index($0, h) == 1); next }
  /^\[[^]]+\]: / { p = 0 }
  p' CHANGELOG.md > <notes>
```

- If people upgrading need to do something (a breaking change, data to check, a
  raised minimum), open with a one-sentence blockquote that says who is affected
  and points to the entry. The explanation and what to do belong in the entry,
  in `CHANGELOG.md` too.
- End with `**Full changelog:**` and the compare link from the latest stable tag
  to `v$V`.
- No `@`-mentions anywhere.

Show the maintainer the version, whether it is a beta, the full notes, and the
PR. Wait for their go-ahead, which covers the merge, the tag and publishing.
If `main` has moved since the checks ran, update the PR and go back to step 4.

Then merge with a merge commit, and tag that commit:

```sh
gh api -X PUT "$R/pulls/<number>/merge" -f merge_method=merge -f sha="$SHA"
MERGE=$(gh api "$R/pulls/<number>" --jq .merge_commit_sha)
git fetch origin main
git show "$MERGE:custom_components/filter_tracker/manifest.json" | grep '"version"'
git tag -a "v$V" "$MERGE" -m "v$V"
git push origin "v$V"
```

The version printed must be `$V` before you tag.

Cloud sessions can't create tags: the push fails with a 403, and so does the
tags API. Don't look for a way around it. Use the release form in step 6
instead, which creates the tag when the maintainer publishes.

## 6. Publish

### With the tag pushed

Check that the tag is on GitHub first. Without it, the release call would
create its own tag from whatever `main` is at that moment.

```sh
gh api "$R/git/ref/tags/v$V" --jq .ref
```

The title is the bare version. For a beta:

```sh
gh api "$R/releases" -f tag_name="v$V" -f name="v$V" -F body=@<notes> \
  -F prerelease=true -f make_latest=false
```

For a stable release:

```sh
gh api "$R/releases" -f tag_name="v$V" -f name="v$V" -F body=@<notes> \
  -F prerelease=false -f make_latest=true
```

### From a cloud session

Give the maintainer a link that opens GitHub's release form already filled in.
Use `PRE=1` for a beta and `PRE=0` for a stable release:

```sh
jq -rn --arg tag "v$V" --arg target "$MERGE" --arg pre "$PRE" --rawfile body <notes> \
  '"https://github.com/bhaggs/ha-filter-tracker/releases/new?tag=\($tag)&target=\($target)&title=\($tag)&prerelease=\($pre)&body=\($body | @uri)"'
```

If the link is over about 8,000 characters, leave out `&body=...` and send the
notes as a file to paste in.

Ask them to check the tag, the target commit and the pre-release box, then press
**Publish release** and say when it's done. The release isn't out until they
have, so don't report it as published. Then go on to step 7.

## 7. Check what was published

There is no zip to build: installs use the repository's files at the tag. Check
those, then read the release back:

```sh
gh api "$R/contents/custom_components/filter_tracker/manifest.json?ref=v$V" \
  -H "Accept: application/vnd.github.raw" | grep '"version"'
gh api "$R/releases/tags/v$V" --jq '.name, .prerelease, .draft, .body'
gh api "$R/releases/latest" --jq .tag_name
```

The version must match the tag, and the title, prerelease flag and notes must be
right. `latest` must be the new release if it is stable, and still the previous
stable release if it is a beta. Give the maintainer the release link.

## Promoting a beta

Don't clear the prerelease flag on a beta: its manifest would still say
`-beta.N`. Cut a stable release from step 1 with the suffix dropped. The notes
are everything under `Unreleased`, including what the betas already covered.
Leave the beta releases and their tags in place.
