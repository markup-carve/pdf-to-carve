# pdf-to-carve

[![CI](https://img.shields.io/github/actions/workflow/status/markup-carve/pdf-to-carve/ci.yml?branch=main&label=CI)](https://github.com/markup-carve/pdf-to-carve/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/pdf-to-carve)](https://pypi.org/project/pdf-to-carve/)
[![License](https://img.shields.io/github/license/markup-carve/pdf-to-carve)](LICENSE)

Convert digital PDFs, scans, and document images to Carve 0.2 source. Extraction produces validated JSON before the deterministic Carve writer runs. See the [Carve documentation](https://markup-carve.github.io/carve/).

## Install

```sh
pip install pdf-to-carve
```

## Usage

```sh
pdf-to-carve document.pdf -o document.crv
```

## Documentation

- [Carve documentation](https://markup-carve.github.io/carve/)
- [Guide](docs/guide.md)
- [Documentation index](docs/README.md)
- [Contributing and development](docs/development.md)
- [Privacy and security](docs/privacy-security.md)
