# Third-party notices

The QQ Space plugin ZIP bundles the following pure-Python packages under `_vendor/` so installation does not depend on the host package resolver or network access at runtime.

| Package | Version | License | Upstream |
| --- | --- | --- | --- |
| aiofiles | 25.1.0 | Apache-2.0 | https://github.com/Tinche/aiofiles |
| anyio | 4.16.0 | MIT | https://github.com/agronholm/anyio |
| apilmoji | 0.3.1 | MIT | https://github.com/fllesser/apilmoji |
| beautifulsoup4 | 4.15.0 | MIT | https://www.crummy.com/software/BeautifulSoup/ |
| certifi | 2026.11.20 | MPL-2.0 | https://github.com/certifi/python-certifi |
| croniter | 7.0.0 | MIT | https://github.com/pallets-eco/croniter |
| emoji | 2.16.0 | BSD | https://github.com/carpedm20/emoji |
| h11 | 0.16.0 | MIT | https://github.com/python-hyper/h11 |
| httpcore | 1.0.9 | BSD-3-Clause | https://github.com/encode/httpcore |
| httpx | 0.29.0 | BSD-3-Clause | https://github.com/encode/httpx |
| idna | 3.21 | BSD-3-Clause | https://github.com/kjd/idna |
| json5 | 0.17.3 | Apache-2.0 | https://github.com/dpranke/pyjson5 |
| python-dateutil | 2.9.0.post0 | Apache-2.0 OR BSD-3-Clause | https://github.com/dateutil/dateutil |
| six | 1.17.0 | MIT | https://github.com/benjaminp/six |
| soupsieve | 2.8.1 | MIT | https://github.com/facelessuser/soupsieve |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| tzdata | 2026.6 | Apache-2.0 | https://github.com/python/tzdata |

License texts included by the upstream wheels remain in each package's `.dist-info` directory. The apilmoji wheel omits its upstream MIT license text, so a copy is included at `_vendor/apilmoji-0.3.1.dist-info/LICENSE`.

The host-provided Python packages `aiohttp`, `pydantic`, and `Pillow` are not bundled. They are declared in `_manifest.json` and supplied by MaiBot.
