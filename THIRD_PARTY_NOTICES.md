# Third-party notices

DataDesk depends on the following open-source packages, installed from PyPI by `uv sync --locked` (versions from `uv.lock`).
They are not included in this repository and remain under their own licences, copyright of their respective authors.

| Package | Version | Licence |
|---|---|---|
| Django | 5.2.19 | BSD-3-Clause |
| asgiref | 3.13.0 | BSD-3-Clause |
| sqlparse | 0.6.1 | BSD-3-Clause |
| psycopg, psycopg-binary | 3.3.9 | LGPL-3.0-only (the binary package bundles libpq and its dependencies under their own licences) |
| openpyxl | 3.1.5 | MIT |
| et-xmlfile | 2.0.0 | MIT |
| defusedxml | 0.7.1 | Python Software Foundation License |
| gunicorn | 23.0.0 | MIT |
| whitenoise | 6.12.0 | MIT |
| cryptography | 46.0.7 | Apache-2.0 OR BSD-3-Clause |
| cffi | 2.1.1 | MIT-0 |
| pycparser | 3.12 | BSD-3-Clause |
| typing-extensions | 4.16.0 | PSF-2.0 |
| tzdata (Windows only) | 2026.6 | Apache-2.0 |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| playwright (tests only) | 1.65.2 | Apache-2.0 |
| greenlet (tests only) | 3.5.6 | MIT AND PSF-2.0 |

Tools and services used but not distributed: Python, PostgreSQL (PostgreSQL License), Chromium (downloaded by Playwright for
tests; BSD-3-Clause and other licences), uv, GitHub Actions, and optionally the OpenAI API (subject to OpenAI's terms, used only
with the user's own key).

psycopg is used as an unmodified library dependency; its source is available from its project.
