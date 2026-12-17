# Subtitle Provider Shared Infrastructure

Built-in subtitle provider modules were removed from this directory in Bazarr+ v2.8.1. Only the
shared provider infrastructure remains here (`__init__.py`, `utils.py`, and `_agent_list.py`), and
those files are maintained normally.

**Do not add subtitle providers here.** Send provider work to the
[Bazarr+ provider catalog](https://github.com/LavX/bazarr-provider-catalog) instead, where providers
ship as plugins installed at runtime through the Provider Hub. A catalog fix reaches users as a
plugin release rather than waiting for a Bazarr+ release, and a provider that breaks cannot take the
application down with it, because the Hub runs plugins out of process.

`docs/writing-a-scraper-provider.md` in the provider catalog repository explains how to write or
maintain a provider plugin.

## Legacy provider ID migration

The Provider Hub tracks which legacy built-in provider ids an official catalog plugin may claim in
`bazarr/provider_hub/migration.py`. Existing installs with removed or retired provider ids remain
safe: startup strips unknown ids from the enabled-providers list, and the settings page renders an
unknown enabled id as a placeholder rather than failing.

Ids omitted from `bazarr/provider_hub/migration.py` are omitted on purpose because their sites are
gone (`podnapisi.net` and `subscenter.info` no longer resolve, and `xsubs.tv` serves an unrelated
site). There is nothing left to port for those ids.
