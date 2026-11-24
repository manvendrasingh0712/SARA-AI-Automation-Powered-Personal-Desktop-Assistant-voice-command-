# Dependency security exceptions

The previously documented setuptools exceptions below applied to the stale
`setuptools==81.0.0` lock pins. They are retained here for audit history; CI no
longer ignores these advisories. Every supported profile now requires
setuptools 84.1.0 or later, ensuring a newly created Windows venv does not
retain its seeded vulnerable setuptools version.

| Package | Advisory | Severity | Reason for exception | Review condition |
| --- | --- | --- | --- | --- |
| `setuptools==81.0.0` (retired) | `PYSEC-2026-3447` / `GHSA-h35f-9h28-mq5c` / `CVE-2026-59890` | Medium (CVSS 6.1) | Historical exception for Unicode normalization in source-distribution file exclusions on macOS APFS/HFS+. | Resolved by the setuptools 83.0.0 fix; CI now audits this advisory without an ignore. |
| `setuptools==81.0.0` (retired) | `GHSA-xmj3-9gf7-h52w` | Low | Historical exception for path traversal through attacker-controlled `namespace_packages.txt` in setuptools' legacy `install_as_egg` path. | Resolved by the setuptools 84.1.0 fix; CI now audits this advisory without an ignore. |

The obsolete `setuptools<82` runtime bound was removed after verifying that
`webrtcvad-wheels==2.0.14.post1` uses `importlib.metadata` on supported Python
3.11. A clean Python 3.11.9 probe imported `webrtcvad`, constructed `Vad()`,
and passed `pip check` with setuptools 84.1.0. CI fails on every unlisted
advisory.

## Resolved finding: SoupSieve

`CVE-2026-126190` (`GHSA-mmhr-3c5m-f64f`, High), `CVE-2026-126193`, and
`CVE-2026-126191` are addressed by requiring SoupSieve 4.1.1 or later. SARA
uses BeautifulSoup tree
traversal for fetched-page extraction and hidden-content removal; source
search found no CSS selector API calls and no `NOCACHE` usage. Python 3.11.5
is the minimum supported patch release. The audit result is considered closed
only after clean-profile `pip-audit` verification; this record is not an
advisory ignore or exception.
