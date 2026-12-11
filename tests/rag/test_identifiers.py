"""Identifier splitting: what goes into identifier_tsv and what a query is turned into."""
import pytest

from weave.rag.identifiers import query_identifiers, expand, identifier_text, query_terms, split_identifier


@pytest.mark.parametrize("token, parts", [
    ("restorePvc", ["restore", "pvc"]),
    ("PvcRestorer", ["pvc", "restorer"]),
    ("restore_pvc", ["restore", "pvc"]),
    ("restore-pvc", ["restore", "pvc"]),
    ("HTTPServer", ["http", "server"]),            # an acronym stays together up to the last capital
    ("parseHTTPResponse", ["parse", "http", "response"]),
    ("sha256Hash", ["sha", "256", "hash"]),
    ("k8s", ["k", "8", "s"]),
    ("OIDC", ["oidc"]),
    ("plain", ["plain"]),
    ("", []),
])
def test_split_identifier(token, parts):
    assert split_identifier(token) == parts


def test_expand_gives_the_whole_word_then_the_parts():
    assert expand("restorePvc") == ["restorepvc", "restore", "pvc"]
    assert expand("restore_pvc") == ["restorepvc", "restore", "pvc"]  # snake and camel meet in the same word
    assert expand("plain") == ["plain"]


def test_one_letter_and_one_digit_parts_are_dropped_but_the_whole_word_stays():
    assert expand("k8s") == ["k8s"]
    assert expand("sha256Hash") == ["sha256hash", "sha", "256", "hash"]


def test_identifier_text_covers_code_paths_and_symbols():
    text = identifier_text("src/restore/k8s/pvc.py", "PvcRestorer.restore_all", "def restorePvc(): pass")
    words = text.split()
    assert {"src", "restore", "k8s", "pvc", "py", "pvcrestorer", "restoreall", "restorepvc"} <= set(words)
    assert words.index("restorepvc") + 1 == words.index("restore", words.index("restorepvc"))  # parts follow the whole


def test_identifier_text_keeps_repeats_for_ranking():
    assert identifier_text("restorePvc restorePvc").split().count("restorepvc") == 2


def test_input_with_a_byte_order_mark_gives_clean_words():
    assert identifier_text("﻿def discoveryDocument(): pass").split()[:3] == ["def", "discoverydocument", "discovery"]
    assert query_terms("﻿restore pvc") == ["restore", "pvc"]


def test_letters_outside_ascii_stay_inside_their_words():
    assert identifier_text("naïve_café résumé") == "naïvecafé naïve café résumé"
    assert query_terms("Größe prüfen") == ["größe", "prüfen"]


def test_query_terms_match_what_the_document_side_writes():
    assert query_terms("restore pvc") == ["restore", "pvc"]
    assert query_terms("restorePvc") == ["restorepvc", "restore", "pvc"]
    assert set(query_terms("restore pvc")) <= set(identifier_text("def restorePvc():").split())


def test_stop_words_are_dropped_from_queries_but_kept_in_chunks():
    assert query_terms("what does the restore job do") == ["restore", "job"]
    assert "the" in identifier_text("the restore job").split()


def test_query_terms_are_distinct_and_ignore_punctuation():
    assert query_terms("Where is the JWKS URI? (the JWKS)") == ["jwks", "uri"]  # question words dropped
    assert query_terms("?!...") == []


def test_query_identifiers_are_the_whole_compound_names_only():
    assert query_identifiers("AUTH_MAX_LOGIN_ATTEMPTS") == ["authmaxloginattempts"]
    assert query_identifiers("Where is TokenIssuer defined? And token_issuer?") == ["tokenissuer"]
    assert query_identifiers("issue access token") == []
    assert query_identifiers("How long is a token valid?") == []
