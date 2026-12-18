# Third-Party Notices & Attributions

DocVault (`01sinigma/DocVault`) is licensed under the **MIT License** ([LICENSE](./LICENSE)).
It builds on and/or bundles the following open-source projects, models, and agent skills.

---

## 1. Frontend Libraries Bundled in `frontend/dist/`

Because compiled builds in `frontend/dist/` include these packages, their copyright and permission notices are reproduced below:

| Package | License | Copyright / Holder |
| --- | --- | --- |
| `react`, `react-dom` | MIT | Copyright (c) Meta Platforms, Inc. and affiliates. |
| `cytoscape` | MIT | Copyright (c) 2016-2026, The Cytoscape Consortium. |
| `lucide-react` | ISC (+ Feather MIT) | Copyright (c) Cole Bemis 2013-2022; Lucide Contributors 2022. |
| `react-markdown` | MIT | Copyright (c) Espen Hovlandsdal |
| `remark-gfm` | MIT | Copyright (c) Titus Wormer `<tituswormer@gmail.com>` |
| `tailwindcss` | MIT | Copyright (c) Tailwind Labs, Inc. |

### MIT License (applicable to MIT components above)

```text
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### ISC License (`lucide-react`)

```text
ISC License

Copyright (c) for portions of Lucide are held by Cole Bemis 2013-2022 as part of
Feather (MIT). All other copyright (c) for Lucide are held by Lucide Contributors 2022.

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```

---

## 2. Python Runtime Dependencies (`pyproject.toml`, installed via `pip`)

| Package | Role | License |
| --- | --- | --- |
| `liteparse` | Local PDF/OCR extraction engine | Apache-2.0 |
| `fastmcp` | Model Context Protocol (MCP) server framework | Apache-2.0 |
| `sqlite-vec` | SQLite vector similarity extension | MIT / Apache-2.0 |
| `fastembed` | Local ONNX embedding & reranking runtime | Apache-2.0 |
| `fastapi` | Web UI REST API framework | MIT |
| `uvicorn` | ASGI server | BSD-3-Clause |
| `cryptography` | AES-256-GCM & PBKDF2 vault encryption | Apache-2.0 / BSD-3-Clause |
| `pypdfium2` | PDF page rendering | Apache-2.0 / BSD-3-Clause |
| `python-docx` | `.docx` parser | MIT |
| `openpyxl` | `.xlsx` parser & exporter | MIT |
| `xlrd` | Legacy `.xls` parser | BSD |
| `striprtf` | `.rtf` parser | BSD-3-Clause |
| `watchdog` | Inbox folder watcher | Apache-2.0 |
| `keyring` | OS keychain integration | MIT |
| `charset-normalizer` | Encoding detection | MIT |
| `httpx` | HTTP client (GitHub Releases updater & tests) | BSD-3-Clause |
| `pydantic` | Request & schema validation | MIT |
| `Pillow` | Image processing & perceptual hashing | HPND / MIT-CMU |
| `PyYAML` | YAML frontmatter parsing | MIT |

---

## 3. Locally Downloaded ML Models (`models/`, not tracked in Git)

Downloaded locally by `setup.py` / `install.sh` / `install.bat` as needed:

- **OCRia-nano** (via LiteParse) — local CPU OCR runtime
- **intfloat/multilingual-e5-small** — MIT License (multilingual embeddings, 384d)
- **BAAI/bge-reranker-v2-m3** — MIT License (cross-encoder search reranker)

---

## 4. Bundled Third-Party Agent Skills (`.agents/skills/`)

- **`Leonxlnx/taste-skill`** (`.agents/skills/design-taste-frontend/`):
  - **License:** MIT License (`Copyright (c) 2026 Leonxlnx`)
  - Includes bundled font files under SIL Open Font License 1.1 (see per-font `OFL.txt` files) and vendored `three.js` components under MIT (`.agents/skills/design-taste-frontend/assets/three/vendor/LICENSE`).
- **`anthropics/skills`** (`.agents/skills/frontend-design/`):
  - **License:** Apache-2.0 (see [`.agents/skills/frontend-design/LICENSE.txt`](./.agents/skills/frontend-design/LICENSE.txt)).
