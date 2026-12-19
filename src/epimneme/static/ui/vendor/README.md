<!-- SPDX-License-Identifier: MIT -->
# Vendored files

Everything here was written by someone else and is committed as downloaded, byte for byte.
Nothing is fetched at runtime or at build time. This note itself is MIT; each file keeps its
own licence.

| sha256 | file | what | source |
|---|---|---|---|
| `a511976d328c8565dd9afb7ced1bbece82b2b40078c6e2fa69967aefade265f5` | `vendor/lit-core.min.js` | Lit 3.3.1, the bundled core build (lit-html + LitElement), BSD-3-Clause | https://cdn.jsdelivr.net/gh/lit/dist@3.3.1/core/lit-core.min.js |
| `45d31799d0db956cc3eb5469346abbd9b7025babc5ff29fab10d7095da992ef1` | `vendor/LICENSE-lit.txt` | Lit's licence | https://raw.githubusercontent.com/lit/lit/lit%403.3.1/LICENSE |
| `f2094bbf6141b359722c4fe454eb6c4b0f0e42cc10cc7af921fc158fceb86539` | `vendor/d3.min.js` | d3 7.9.0, the bundled UMD build, ISC; the same file the retired dashboard loaded from the CDN (`tests/test_ui.py` checks its sha384 against that dashboard's SRI) | https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js |
| `3e6849627f74ff73c257a3ae1efb574015d94fc1035c05ec3c15805165efcbc4` | `vendor/LICENSE-d3.txt` | d3's licence | https://raw.githubusercontent.com/d3/d3/v7.9.0/LICENSE |
| `b5ad7bd39f996144915f0ad9849a90183b27d8c28ad97ed98af5b1bebc51f6b1` | `fonts/IBMPlexSans-Regular-Latin1.woff2` | IBM Plex Sans 1.1.0, Latin-1 subset, OFL-1.1 | https://cdn.jsdelivr.net/npm/@ibm/plex-sans@1.1.0/fonts/split/woff2/IBMPlexSans-Regular-Latin1.woff2 |
| `b5610af04d0d4b5a14a621d96d974b993e945a065db1a8861918f69ef9321934` | `fonts/IBMPlexSans-Medium-Latin1.woff2` | IBM Plex Sans 1.1.0, Latin-1 subset, OFL-1.1 | https://cdn.jsdelivr.net/npm/@ibm/plex-sans@1.1.0/fonts/split/woff2/IBMPlexSans-Medium-Latin1.woff2 |
| `fff0ab3a88b0b4aa0b693e4f0201359a15183b08e3fa5696d1918d8f0ade8ad5` | `fonts/IBMPlexSans-SemiBold-Latin1.woff2` | IBM Plex Sans 1.1.0, Latin-1 subset, OFL-1.1 | https://cdn.jsdelivr.net/npm/@ibm/plex-sans@1.1.0/fonts/split/woff2/IBMPlexSans-SemiBold-Latin1.woff2 |
| `10d3c7fa7eaf48e78db24f317b64f008a75e00f63a68bb3c2afc6ef51e58674f` | `fonts/IBMPlexMono-Regular-Latin1.woff2` | IBM Plex Mono 1.1.0, Latin-1 subset, OFL-1.1 | https://cdn.jsdelivr.net/npm/@ibm/plex-mono@1.1.0/fonts/split/woff2/IBMPlexMono-Regular-Latin1.woff2 |
| `5a04b514a778c1ae60bf8a8cfd512597f298f4e51eeecbbb4d87bf21c7b932ba` | `fonts/IBMPlexMono-Medium-Latin1.woff2` | IBM Plex Mono 1.1.0, Latin-1 subset, OFL-1.1 | https://cdn.jsdelivr.net/npm/@ibm/plex-mono@1.1.0/fonts/split/woff2/IBMPlexMono-Medium-Latin1.woff2 |
| `7e6b2818edbd8f6a01ae80641cc8f16a51080d08fb4e532be3a0b6f74adb07da` | `fonts/LICENSE-IBM-Plex.txt` | The fonts' licence (identical in both packages) | https://cdn.jsdelivr.net/npm/@ibm/plex-sans@1.1.0/LICENSE.txt |

Downloaded 2026-12-18. `tests/test_ui.py` checks every file against this table and fails on a
file that is not listed.

## Notes

- **Lit** is the `lit/dist` repository's prebuilt single-file ES module, so there is no npm
  install and no bundler. It exports `LitElement`, `html`, `svg`, `css`, `nothing`, `render`
  and `noChange`. Directives (`repeat`, `classMap`, `styleMap`, `unsafeHTML`...) are **not** in
  the core build, on purpose: the UI does not need them, and `unsafeHTML` is banned by test.
- **d3** is loaded only by the Graph page, with `import()` on first use. d3 publishes no
  single-file ES module, so this is its single-file UMD build: imported as a module it
  finds no `exports` or `define` and sets `globalThis.d3`, which the page reads. It builds
  the drawing with `setAttribute` and `textContent`, and sets the odd style through
  `element.style`, which `style-src 'self'` allows (only `style="..."` in markup is
  blocked). Its `.html()` method exists in the file but the page never calls it.
- **Fonts** are the Latin-1 subset only (about 100 KB for five files). Text outside it falls
  back to the system font named after Plex in `styles.css`. The OFL lets the files be
  bundled and redistributed with software provided the licence travels with them and they
  are not sold alone; they are unmodified, so the Reserved Font Name is untouched.

## Updating one

1. Download the new version from the same place into a scratch directory; read its licence.
2. Replace the file, then put the new `sha256sum` and URL in the table above and the
   version in `NOTICE` at the top of the repository.
3. Run `pytest tests/test_ui.py` and load every page once in both themes.
