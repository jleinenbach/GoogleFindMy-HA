# tests/test_translation_portuguese_variants.py
"""``pt.json`` is European and ``pt-BR.json`` Brazilian Portuguese; no text is cut off.

Both files were added with the same Brazilian texts, and later edits copied the
words around them. The key and placeholder checks cannot see that: every key was
present and every placeholder matched. Many of these texts also had lost
everything after their first sentence, so an error said what failed but not what
to do about it.

The word lists name forms that belong to the other variant. They were compared
with the translations Home Assistant ships: a pattern has a lower rate per word
in its wrong variant than in its own. Two kinds are exempt: the terms for
*feature group* are this integration's own, and a native reader's decision goes
before the comparison (*conta Google*). Some listed words have a second meaning
that is correct in both variants (*excluir* is also "to leave out"); this
integration has no use for it, so reword such a text or narrow the pattern. The
lists are not a spell checker. A text can pass and still be poor Portuguese, so
a new text needs a reader of that variant.

The name of Google's app is no word of a variant. Each file uses the name Google
Play shows in that country, *Localizador da Google* or *Localizador do Google*,
and neither file uses one of ``WRONG_APP_NAMES``. *Google Find My Device* is not
one of them: a text may keep that name, and the test does not report it. A longer
text still equal to the English one is skipped, so *Find Hub* in it is not reported.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "googlefindmy"
_TRANSLATIONS = _ROOT / "translations"

# codespell:ignore-begin
# Brazilian form (regular expression, whole words) -> European wording.
BRAZILIAN_FORMS: Mapping[str, str] = {
    r"arquivos?": "ficheiro",
    r"senhas?": "palavra-passe",
    r"conex(?:ão|ões)": "ligação",
    r"conect(?:ar|ado|ada|ados|adas|e|ou)": "ligar",
    r"excluir|exclu[ií]d[oa]s?|exclua|excluiu|exclusão": "eliminar",
    r"registros?|registrar": "registo, registar",
    r"configurações": "definições",
    r"reparos?": "reparação",
    r"detec(?:t\w+|ção|ções)": "detetar, deteção",
    r"por padrão": "por predefinição",
    r"status": "estado",
    r"solicitaç(?:ão|ões)": "pedido",
    r"desenvolvedor(?:es)?": "Ferramentas (the menu Developer Tools)",
    r"\w*[ôê][nm]ic[oa]s?": "acute accent, as in canónico",
    r"faltando": "em falta",
    r"gerenci\w+": "gerir",
    r"revise": "reveja",
    r"usuári[oa]s?": "utilizador",
    r"telas?": "ecrã",
    r"celular(?:es)?": "telemóvel",
    r"aplicativos?": "aplicação",
    r"compartilh\w+": "partilhar",
    r"você|vocês": "third person without the pronoun",
    r"contatos?": "contacto",
    r"rastreamento": "rastreio",
    r"criptograf\w+": "encriptação",
    r"salvar|salvou|salv[oa]s": "guardar",
    r"em uma?": "num, numa",
    r"grupos? de recursos": "grupo de funcionalidades",
    r"localizador do google": "Localizador da Google",
    r"contas? do google": "conta Google",
}

# European form (regular expression, whole words) -> Brazilian wording.
EUROPEAN_FORMS: Mapping[str, str] = {
    r"ficheiros?": "arquivo",
    r"palavras?-passe": "senha",
    r"registos?|registar": "registro, registrar",
    r"definições": "configurações",
    r"dete(?:t(?!ive)\w+|ção|ções)": "detectar, detecção",
    r"\w*[óé][nm]ic[oa]s?": "circumflex, as in canônico",
    r"utilizador(?:es)?": "usuário",
    r"ecrãs?": "tela",
    r"telemóve(?:l|is)": "celular",
    r"partilh\w+": "compartilhar",
    r"contactos?": "contato",
    r"controlos?": "controle",
    r"grupos? de funcionalidades": "grupo de recursos",
    r"localizador da google": "Localizador do Google",
}

# Names Google's app has in neither country (regular expressions, whole words).
WRONG_APP_NAMES = (r"find hub", r"encontr(?:e|ar) (?:o )?meu")

# Everything that is wrong in a file -> the wording of that file.
PT_FORMS: Mapping[str, str] = {
    **BRAZILIAN_FORMS,
    **dict.fromkeys(WRONG_APP_NAMES, "Localizador da Google"),
}
PT_BR_FORMS: Mapping[str, str] = {
    **EUROPEAN_FORMS,
    **dict.fromkeys(WRONG_APP_NAMES, "Localizador do Google"),
}
# codespell:ignore-end

VARIANTS = (("pt.json", PT_FORMS), ("pt-BR.json", PT_BR_FORMS))

# European words with two meanings: the English text decides which one is right.
# An English text with both words (polling and search) is not checked.
# (English pattern, English pattern that lifts the rule, wrong word, right word)
EUROPEAN_SENSES = (
    (r"poll(?:s|ed|ing)?", r"search\w*", r"pesquis\w*", "consulta"),
    (r"search\w*", r"poll(?:s|ed|ing)?", r"consultas?", "pesquisa"),
    (r"labels?", r"tags?", r"etiquetas?", "rótulo"),
)

# Placeholders, code spans and link targets hold identifiers, not prose.
_NOT_PROSE = re.compile(r"\{[^{}]*\}|`[^`]*`|\]\([^)]*\)")

# A text this short compared with the English one has lost a part. Short labels
# vary too much, so only longer English texts are compared.
# The complete texts of the present languages all reach 0.65; a language with a
# denser script (Chinese, for example) needs its own ratio.
MIN_ENGLISH_LENGTH = 60
MIN_LENGTH_RATIO = 0.5

# An English text of this many words or more is no label that could be the same
# word in Portuguese, so an equal text was never translated.
UNTRANSLATED_MIN_WORDS = 4


def _texts(node: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, Mapping):
        for key, value in node.items():
            yield from _texts(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, str):
        yield path, node


def _load(path: Path) -> dict[str, str]:
    return dict(_texts(json.loads(path.read_text(encoding="utf-8"))))


def variant_findings(
    texts: Mapping[str, str], forms: Mapping[str, str], english: Mapping[str, str]
) -> list[str]:
    """Return ``<key>: <word> -> <replacement>`` for each match of ``forms``.

    A longer text equal to the English one is not Portuguese and is skipped. A
    label is not: *Status* is English and Brazilian, but not European.
    """
    findings: list[str] = []
    for key, text in texts.items():
        if text == english.get(key) and len(text.split()) >= UNTRANSLATED_MIN_WORDS:
            continue
        prose = _NOT_PROSE.sub(" ", text)
        for form, replacement in forms.items():
            pattern = rf"(?<![\w-])(?:{form})(?!\w)"
            findings.extend(
                f"{key}: {match[0]} -> {replacement}"
                for match in re.finditer(pattern, prose, re.IGNORECASE)
            )
    return findings


def _has(pattern: str, text: str) -> bool:
    return re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE) is not None


def sense_findings(texts: Mapping[str, str], english: Mapping[str, str]) -> list[str]:
    """Return ``<key>: <right word>`` where a word has the wrong of its meanings."""
    return [
        f"{key}: {right}"
        for key, text in texts.items()
        for source, lifts, wrong, right in EUROPEAN_SENSES
        if _has(source, english.get(key, ""))
        and not _has(lifts, english.get(key, ""))
        and _has(wrong, text)
    ]


def cut_off_findings(texts: Mapping[str, str], english: Mapping[str, str]) -> list[str]:
    """Return one line per text with outer whitespace or far below English length."""
    findings: list[str] = []
    for key, text in texts.items():
        source = english.get(key, "")
        if text != text.strip():
            findings.append(f"WHITESPACE {key}")
        elif (
            len(source) >= MIN_ENGLISH_LENGTH
            and len(text) < len(source) * MIN_LENGTH_RATIO
        ):
            findings.append(f"SHORT {key}")
    return findings


@pytest.mark.parametrize(("name", "forms"), VARIANTS)
def test_portuguese_file_keeps_its_variant(name: str, forms: Mapping[str, str]) -> None:
    """Neither file uses a word of the other variant or a wrong app name."""
    english = _load(_TRANSLATIONS / "en.json")
    findings = variant_findings(_load(_TRANSLATIONS / name), forms, english)
    assert not findings, f"{name}:\n" + "\n".join(findings)


def test_european_words_keep_their_sense() -> None:
    """*Consulta* is polling, *pesquisa* a search, *rótulo* a label."""
    findings = sense_findings(
        _load(_TRANSLATIONS / "pt.json"), _load(_TRANSLATIONS / "en.json")
    )
    assert not findings, "\n".join(findings)


@pytest.mark.parametrize(
    "path",
    [_ROOT / "strings.json", *sorted(_TRANSLATIONS.glob("*.json"))],
    ids=lambda path: path.name,
)
def test_no_text_is_cut_off(path: Path) -> None:
    """No text has outer whitespace or less than half the English length."""
    findings = cut_off_findings(_load(path), _load(_TRANSLATIONS / "en.json"))
    assert not findings, f"{path.name}:\n" + "\n".join(findings)


# codespell:ignore-begin
@pytest.mark.parametrize(
    ("forms", "text", "words"),
    [
        (BRAZILIAN_FORMS, "Cole o arquivo e a Senha.", ["arquivo", "Senha"]),
        (BRAZILIAN_FORMS, "Status da conexão", ["Status", "conexão"]),
        (BRAZILIAN_FORMS, "Um ID canônico foi detectado", ["canônico", "detectado"]),
        (BRAZILIAN_FORMS, "Grupo de recursos", ["Grupo de recursos"]),
        (BRAZILIAN_FORMS, "Falha ao conectar-se. Exclua-o.", ["conectar", "Exclua"]),
        (BRAZILIAN_FORMS, "A palavra-passe; controle o dispositivo", []),
        (BRAZILIAN_FORMS, "Erro {status}, atributo `status`, [guia](a/status)", []),
        (BRAZILIAN_FORMS, "Não é possível excluí-lo; a configuração mantém-se", []),
        (BRAZILIAN_FORMS, "Uma conta do Google", ["conta do Google"]),
        (BRAZILIAN_FORMS, "As contas do Google", ["contas do Google"]),
        (BRAZILIAN_FORMS, "Localizador do Google", ["Localizador do Google"]),
        (BRAZILIAN_FORMS, "Localizador da Google, conta Google", []),
        (BRAZILIAN_FORMS, "O hub do Google Find My. Inicie sessão no Google", []),
        (EUROPEAN_FORMS, "O ficheiro foi detetado", ["ficheiro", "detetado"]),
        (EUROPEAN_FORMS, "O arquivo foi detectado por um detetive", []),
        (EUROPEAN_FORMS, "Localizador da Google", ["Localizador da Google"]),
    ],
)
def test_variant_predicate(
    forms: Mapping[str, str], text: str, words: list[str]
) -> None:
    """The predicate names foreign words and leaves identifiers and prose alone."""
    found = variant_findings({"key": text}, forms, {})
    assert sorted(line.split(": ", 1)[1].split(" -> ")[0] for line in found) == sorted(
        words
    )


@pytest.mark.parametrize(
    ("name", "app"),
    [("pt.json", "Localizador da Google"), ("pt-BR.json", "Localizador do Google")],
)
def test_app_name_predicate(name: str, app: str) -> None:
    """A wrong app name is reported with the right one; other names are not."""
    forms = dict(VARIANTS)[name]
    for wrong in ("Find Hub", "Encontre Meu", "Encontrar meu", "Encontre o meu"):
        assert variant_findings({"key": f"No {wrong} Dispositivo"}, forms, {}) == [
            f"key: {wrong} -> {app}"
        ]
    right = f"{app}; Google Find My Device; Google Find My Device sign-in; hub Find My"
    assert variant_findings({"key": right}, forms, {}) == []


@pytest.mark.parametrize(
    ("source", "text", "findings"),
    [
        ("Next poll", "Próxima pesquisa", ["key: consulta"]),
        ("Next poll", "Próxima consulta", []),
        ("Polled updates", "Atualizações pesquisadas", ["key: consulta"]),
        ("Polling is off", "A pesquisa está desativada", ["key: consulta"]),
        ("Full search", "Consulta completa", ["key: pesquisa"]),
        ("Full search", "Pesquisa completa. Consulte o registo.", []),
        ("The search needs polling", "A pesquisa precisa da consulta", []),
        ("Source label", "Etiqueta de origem", ["key: rótulo"]),
        ("Label of the tag", "Rótulo da etiqueta", []),
    ],
)
def test_sense_predicate(source: str, text: str, findings: list[str]) -> None:
    """The English text decides which of two Portuguese words is right."""
    assert sense_findings({"key": text}, {"key": source}) == findings


def test_untranslated_text_is_skipped_but_a_label_is_not() -> None:
    """An English sentence is no Portuguese text; an English label may be wrong."""
    sentence = "Status of the last request"
    texts = {"sentence": sentence, "label": "Status"}
    assert variant_findings(texts, BRAZILIAN_FORMS, texts) == [
        "label: Status -> estado"
    ]


# One example per pattern, in the order of the lists.
BRAZILIAN_EXAMPLES = (
    "arquivos senha conexões conectado excluída registro configurações reparo "
    "detecção;por padrão;status solicitações desenvolvedor eletrônico faltando "
    "gerenciar revise usuário tela celular aplicativo compartilhar você contato "
    "rastreamento criptografia salvar;em um;grupo de recursos;localizador do google;"
    "conta do Google"
)
EUROPEAN_EXAMPLES = (
    "ficheiro palavra-passe registo definições deteção eletrónico utilizador ecrã "
    "telemóvel partilhar contacto controlo;grupo de funcionalidades;"
    "localizador da google"
)
APP_NAME_EXAMPLES = ";find hub;encontre meu"
# An example that starts like this is one phrase, not a list of words.
PHRASE_STARTS = (
    "por ",
    "em ",
    "grupo ",
    "localizador ",
    "conta ",
    "find ",
    "encontre ",
)


@pytest.mark.parametrize(
    ("forms", "examples"),
    [
        (PT_FORMS, BRAZILIAN_EXAMPLES + APP_NAME_EXAMPLES),
        (PT_BR_FORMS, EUROPEAN_EXAMPLES + APP_NAME_EXAMPLES),
    ],
)
def test_every_pattern_matches_its_example(
    forms: Mapping[str, str], examples: str
) -> None:
    """A misspelled pattern would otherwise never report anything."""
    phrases = [
        phrase
        for part in examples.split(";")
        for phrase in ([part] if part.startswith(PHRASE_STARTS) else part.split())
    ]
    assert len(phrases) == len(forms)
    for (form, replacement), phrase in zip(forms.items(), phrases, strict=True):
        assert variant_findings({"key": phrase}, {form: replacement}, {}) == [
            f"key: {phrase} -> {replacement}"
        ]


# codespell:ignore-end
def test_cut_off_predicate() -> None:
    """The predicate reports both shapes of a lost ending and nothing else."""
    english = {
        "space": "Failed. Please try again.",
        "short": "The migration failed. Remove the integration and then add it again.",
        "label": "Default interval",
        "whole": "The migration failed. Remove the integration and then add it again.",
    }
    texts = {
        "space": "Falhou. ",
        "short": "A migração falhou.",
        "label": "Padrão",
        "whole": "A migração falhou. Remova a integração e adicione-a novamente.",
    }
    assert cut_off_findings(texts, english) == ["WHITESPACE space", "SHORT short"]
