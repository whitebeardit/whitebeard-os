#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6,<7"]
# ///
"""jarvis_addons.py — catálogo de add-ons: os que existem, os que estão ligados e onde mora cada um.

Uso: jarvis_addons.py [--home $JARVIS_HOME] [--tenant jarvis.yaml] [--json]

De onde vêm: a pasta addons/ deste repositório (públicos), a lista `addon_catalog` do jarvis.yaml (os do tenant, um
repositório privado por exemplo) e os que já estão ligados ($JARVIS_HOME/addons.json). Não há lista à parte: a ficha é
o próprio addon.yaml (`addon`, `title`, `description`, `status`). O render usa `resolve` para aceitar
`--addon <nome>`. Só lê; quem liga e desliga é o bootstrap.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import yaml

NAME_RE = r"^[a-z0-9][a-z0-9-]*$"
STATE = "addons.json"
AVAILABLE, DEVELOPMENT = "available", "development"


class CatalogError(Exception):
    pass


def localized(value: object, language: str) -> str:
    """title e description aceitam um texto só ou um mapa por idioma ({en: ..., pt-BR: ...})."""
    if isinstance(value, dict):
        value = value.get(language) or value.get("en") or next(iter(value.values()), "")
    return str(value or "")


def read_card(path: Path, source: str, language: str) -> dict:
    """A ficha de um add-on. Problema no arquivo vira `error`: um add-on quebrado não esconde os outros."""
    card = {"name": path.parent.name, "title": path.parent.name, "description": "", "status": AVAILABLE, "source": source,
            "path": str(path), "enabled": False, "secrets": [], "error": None}
    try:
        d = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not re.match(NAME_RE, str(d.get("addon", ""))):
            raise ValueError("falta `addon: <nome>`")
        card.update(name=d["addon"], title=localized(d.get("title"), language) or d["addon"],
                    description=localized(d.get("description"), language), status=d.get("status", AVAILABLE),
                    secrets=[s["name"] for s in d.get("secrets") or [] if s.get("required")])
    except FileNotFoundError:
        card["error"] = "arquivo não encontrado nesta máquina"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as e:
        card["error"] = f"addon.yaml inválido: {' '.join(str(e).split())}"
    return card


def catalog(repo: Path, tenant: Path | None, home: Path | None, language: str | None = None) -> list[dict]:
    data: dict = {}
    if tenant and tenant.is_file():
        data = yaml.safe_load(tenant.read_text(encoding="utf-8")) or {}
    language = language or os.environ.get("JARVIS_LANGUAGE") or data.get("language") or "en"
    sources = [(p.resolve(), "kernel") for p in sorted((repo / "addons").glob("*/addon.yaml"))]
    for entry in data.get("addon_catalog") or []:
        sources.append(((tenant.parent / Path(entry).expanduser()).resolve(), "tenant"))
    enabled: dict[str, Path] = {}
    if home and (home / STATE).is_file():
        try:
            enabled = {e["addon"]: Path(e["path"]) for e in json.loads((home / STATE).read_text(encoding="utf-8"))}
        except (ValueError, KeyError, TypeError):
            raise CatalogError(f"{home / STATE} ilegível") from None
    sources += [(p.resolve(), "installed") for p in enabled.values()]
    cards: list[dict] = []
    seen: set[Path] = set()
    for path, source in sources:
        if path in seen:
            continue
        seen.add(path)
        cards.append(read_card(path, source, language))
    on = {p.resolve(): n for n, p in enabled.items()}
    for c in cards:
        if Path(c["path"]) in on:
            c["enabled"] = True
            c["name"] = on[Path(c["path"])]
    return sorted(cards, key=lambda c: (c["name"], c["path"]))


def resolve(name: str, cards: list[dict]) -> str:
    """Caminho do addon.yaml de um nome do catálogo."""
    found = [c for c in cards if c["name"] == name]
    if not found:
        names = ", ".join(sorted({c["name"] for c in cards})) or "nenhum"
        raise CatalogError(f"{name}: não está no catálogo (disponíveis: {names})")
    if len(found) > 1:
        raise CatalogError(f"{name}: há mais de um no catálogo ({', '.join(c['path'] for c in found)}); aponte o addon.yaml")
    card = found[0]
    if card["error"]:
        raise CatalogError(f"{name}: {card['error']} ({card['path']})")
    if card["status"] == DEVELOPMENT and not card["enabled"]:
        raise CatalogError(f"{name}: ainda em desenvolvimento, não dá para ligar pelo nome")
    return card["path"]


def is_name(value: str) -> bool:
    return bool(re.match(NAME_RE, value)) and not Path(value).is_file()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", default=os.environ.get("JARVIS_HOME", str(Path.home() / ".jarvis")))
    ap.add_argument("--tenant", help="jarvis.yaml (padrão: o da instalação)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    home = Path(a.home).expanduser()
    tenant = Path(a.tenant).expanduser().resolve() if a.tenant else None
    if tenant is None and (home / "tenant.path").is_file():
        tenant = Path((home / "tenant.path").read_text(encoding="utf-8").strip())
    try:
        cards = catalog(Path(__file__).resolve().parents[2], tenant, home)
    except (CatalogError, OSError, yaml.YAMLError) as e:
        print(f"[addons] ERRO: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(cards, ensure_ascii=False, indent=2))
        return 0
    if not cards:
        print("nenhum add-on no catálogo")
    for c in cards:
        state = ("com problema" if c["error"] else "ligado" if c["enabled"]
                 else "em desenvolvimento" if c["status"] == DEVELOPMENT else "disponível")
        print(f"{c['name']}  [{state}]  {c['title']}")
        for line in (c["error"], c["description"], f"precisa de: {', '.join(c['secrets'])}" if c["secrets"] else None):
            if line:
                print(f"    {line}")
    if any(c["status"] == AVAILABLE and not c["enabled"] and not c["error"] for c in cards):
        print("\nligar: ./bootstrap.sh --apply --addon <nome>")
    if any(c["enabled"] for c in cards):
        print("desligar: ./bootstrap.sh --apply --remove-addon <nome>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
