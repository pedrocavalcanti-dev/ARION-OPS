"""Explicit project aliases used only for analytical grouping and filters."""
import re
import unicodedata


PROJECT_ALIASES = {
    "BDN": "BRADESCO",
    "BDN BRADESCO": "BRADESCO",
    "BRAD": "BRADESCO",
    "BRADESCO": "BRADESCO",
    "PROJETO BRADESCO": "BRADESCO",
    "BB": "BANCO DO BRASIL",
    "BCO BRASIL": "BANCO DO BRASIL",
    "PROJETO BB": "BANCO DO BRASIL",
    "BANCO DO BRASIL": "BANCO DO BRASIL",
    "CEF": "CAIXA ECONÔMICA",
    "PROJETO CEF": "CAIXA ECONÔMICA",
    "CAIXA": "CAIXA ECONÔMICA",
    "CAIXA ECONOMICA": "CAIXA ECONÔMICA",
    "CAIXA ECONOMICA FEDERAL": "CAIXA ECONÔMICA",
    "PROJETO CAIXA": "CAIXA ECONÔMICA",
    "BANCO CSF": "CARREFOUR",
    "PROJETO CARREFOUR": "CARREFOUR",
    "CARREFOUR": "CARREFOUR",
    "FUST UBS": "FUST",
    "PROJETO FUST": "FUST",
    "FUST": "FUST",
    "ECT": "CORREIOS",
    "PROJETO CORREIOS": "CORREIOS",
    "CORREIOS": "CORREIOS",
    "BOTICARIO": "O BOTICÁRIO",
    "O BOTICARIO": "O BOTICÁRIO",
    "O BOTICÁRIO": "O BOTICÁRIO",
}


def project_comparison_key(value):
    folded = unicodedata.normalize("NFKD", str(value or ""))
    folded = "".join(char for char in folded if not unicodedata.combining(char)).upper()
    folded = re.sub(r"[-_\u2010-\u2015]+", " ", folded)
    return " ".join(folded.split())


def canonical_project_name(value):
    """Return a canonical display/filter name without changing the source value."""
    raw = " ".join(str(value or "").split())
    return PROJECT_ALIASES.get(project_comparison_key(raw), raw)


def display_project_name(value):
    """Render the shared canonical project identity as a readable business label."""
    canonical = canonical_project_name(value)
    if not canonical:
        return ""
    key = project_comparison_key(canonical)
    if key in {"FUST", "BB", "BDN", "ISP", "NOC"}:
        return key
    words = canonical.casefold().split()
    return " ".join(
        word if word in {"do", "da", "dos", "das", "de", "e"} else word.capitalize()
        for word in words
    )


def project_alias_groups(raw_names):
    """Group a small distinct project catalog and retain its source spellings."""
    grouped = {}
    labels = {}
    for raw in raw_names:
        if not str(raw or "").strip():
            continue
        canonical = canonical_project_name(raw)
        key = project_comparison_key(canonical)
        if key not in labels:
            labels[key] = canonical
        grouped.setdefault(labels[key], set()).add(raw)
    return {
        canonical: tuple(sorted(values, key=lambda value: (value.casefold(), value)))
        for canonical, values in grouped.items()
    }


def matching_raw_projects(raw_names, requested):
    """Return every raw spelling in ``raw_names`` matching ``requested`` canonically."""
    target_key = project_comparison_key(canonical_project_name(requested))
    if not target_key:
        return ()
    return tuple(sorted(
        {
            raw for raw in raw_names
            if str(raw or "").strip()
            and project_comparison_key(canonical_project_name(raw)) == target_key
        },
        key=lambda value: (value.casefold(), value),
    ))
